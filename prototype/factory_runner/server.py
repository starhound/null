"""Reference HTTP queue + review server for the factory runner fixture.

Workers only speak HTTP (claim / renew / submit) and hold a fencing token; they
never open SQLite.  Approvals are bound to the exact (candidate_sha,
test_revision, evidence_digest) triple and are append-only: changing anything
records a supersession row with a reason instead of deleting or editing the
old approval.

This is a small reference implementation of @default's contract so the runner
and end-to-end fixture can be exercised today; @default owns the real schema.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import re
import sqlite3
import subprocess
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

_APPROVE_FIELDS = ("candidate_sha", "test_revision", "evidence_digest")


def _now() -> float:
    return time.time()


def _canon(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _digest(obj: Any) -> str:
    return "sha256:" + hashlib.sha256(_canon(obj).encode()).hexdigest()


def checks_digest(checks: list[dict[str, Any]]) -> str:
    return _digest(sorted(checks, key=lambda c: c["name"]))


def test_revision_for(test_files: list[dict[str, str]]) -> str:
    ordered = sorted(({"path": f["path"], "content": f["content"]} for f in test_files), key=lambda f: f["path"])
    return _digest(ordered)


class ApiError(Exception):
    def __init__(self, status: int, code: str, reason: str | None = None, detail: Any = None):
        super().__init__(code)
        self.status = status
        self.code = code
        self.reason = reason
        self.detail = detail

    def payload(self) -> dict[str, Any]:
        out: dict[str, Any] = {"error": self.code}
        if self.reason is not None:
            out["reason"] = self.reason
        if self.detail is not None:
            out["detail"] = self.detail
        return out


class Store:
    def __init__(self, path: str | Path):
        self.path = str(path)
        con = self._connect()
        try:
            con.execute("PRAGMA journal_mode=WAL")
            con.executescript(
                """
                CREATE TABLE IF NOT EXISTS work_orders (
                    id TEXT PRIMARY KEY,
                    repo TEXT NOT NULL,
                    baseline_sha TEXT NOT NULL,
                    candidate_sha TEXT NOT NULL,
                    test_revision TEXT NOT NULL,
                    test_files_json TEXT NOT NULL,
                    required_checks_json TEXT NOT NULL,
                    checks_digest TEXT NOT NULL,
                    evidence_digest TEXT,
                    approval_state TEXT NOT NULL DEFAULT 'none',
                    decision_reason TEXT,
                    current_approval_id INTEGER,
                    current_change_request_id INTEGER,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    work_order_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    commit_sha TEXT NOT NULL,
                    test_revision TEXT NOT NULL,
                    required_checks_json TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued',
                    lease_owner TEXT,
                    lease_token INTEGER NOT NULL DEFAULT 0,
                    lease_expires_at REAL,
                    attempt INTEGER NOT NULL DEFAULT 0,
                    result_json TEXT,
                    evidence_digest TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS approvals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    work_order_id TEXT NOT NULL,
                    candidate_sha TEXT NOT NULL,
                    test_revision TEXT NOT NULL,
                    evidence_digest TEXT NOT NULL,
                    checks_digest TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS approval_supersessions (
                    approval_id INTEGER PRIMARY KEY,
                    reason TEXT NOT NULL,
                    superseded_at REAL NOT NULL,
                    superseded_for_candidate_sha TEXT,
                    superseded_for_test_revision TEXT,
                    superseded_for_checks_digest TEXT,
                    superseded_for_evidence_digest TEXT
                );
                CREATE TABLE IF NOT EXISTS change_requests (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    work_order_id TEXT NOT NULL,
                    candidate_sha TEXT NOT NULL,
                    test_revision TEXT NOT NULL,
                    evidence_digest TEXT NOT NULL,
                    comment TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    resolved_at REAL,
                    resolved_by_candidate_sha TEXT
                );
                """
            )
            # Additive migrations for databases created before later contract additions.
            sup_cols = {r[1] for r in con.execute("PRAGMA table_info(approval_supersessions)")}
            if "superseded_for_evidence_digest" not in sup_cols:
                con.execute("ALTER TABLE approval_supersessions ADD COLUMN superseded_for_evidence_digest TEXT")
            wo_cols = {r[1] for r in con.execute("PRAGMA table_info(work_orders)")}
            if "decision_reason" not in wo_cols:
                con.execute("ALTER TABLE work_orders ADD COLUMN decision_reason TEXT")
            if "current_change_request_id" not in wo_cols:
                con.execute("ALTER TABLE work_orders ADD COLUMN current_change_request_id INTEGER")
        finally:
            con.close()

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.path, timeout=10.0, isolation_level=None)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA busy_timeout=10000")
        return con

    @contextmanager
    def tx(self):
        con = self._connect()
        con.execute("BEGIN IMMEDIATE")
        try:
            yield con
            con.execute("COMMIT")
        except Exception:
            con.execute("ROLLBACK")
            raise
        finally:
            con.close()


# ---------------------------------------------------------------------------
# View builders
# ---------------------------------------------------------------------------

def _run_view(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    result = json.loads(row["result_json"]) if row["result_json"] else None
    return {
        "run_id": row["run_id"],
        "work_order_id": row["work_order_id"],
        "role": row["role"],
        "commit_sha": row["commit_sha"],
        "test_revision": row["test_revision"],
        "status": row["status"],
        "attempt": row["attempt"],
        "evidence_digest": row["evidence_digest"],
        "result": result,
    }


def _approval_history(con: sqlite3.Connection, work_order_id: str, current_id: int | None) -> list[dict[str, Any]]:
    rows = con.execute(
        """
        SELECT a.*, s.reason AS supersession_reason, s.superseded_at AS superseded_at,
               s.superseded_for_candidate_sha AS sup_candidate_sha,
               s.superseded_for_test_revision AS sup_test_revision,
               s.superseded_for_checks_digest AS sup_checks_digest,
               s.superseded_for_evidence_digest AS sup_evidence_digest
        FROM approvals a
        LEFT JOIN approval_supersessions s ON s.approval_id = a.id
        WHERE a.work_order_id = ?
        ORDER BY a.id ASC
        """,
        (work_order_id,),
    ).fetchall()
    history = []
    for r in rows:
        state = "active" if current_id is not None and r["id"] == current_id else "superseded"
        history.append(
            {
                "id": r["id"],
                "candidate_sha": r["candidate_sha"],
                "test_revision": r["test_revision"],
                "evidence_digest": r["evidence_digest"],
                "checks_digest": r["checks_digest"],
                "created_at": r["created_at"],
                "state": state,
                "supersession_reason": r["supersession_reason"],
                "superseded_at": r["superseded_at"],
                "superseded_for": {
                    "candidate_sha": r["sup_candidate_sha"],
                    "test_revision": r["sup_test_revision"],
                    "checks_digest": r["sup_checks_digest"],
                    "evidence_digest": r["sup_evidence_digest"],
                }
                if r["supersession_reason"]
                else None,
            }
        )
    return history


def _change_request_view(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {
        "id": row["id"],
        "comment": row["comment"],
        "created_at": row["created_at"],
        "candidate_sha": row["candidate_sha"],
        "test_revision": row["test_revision"],
        "evidence_digest": row["evidence_digest"],
        "resolved_at": row["resolved_at"],
        "resolved_by_candidate_sha": row["resolved_by_candidate_sha"],
    }


def _work_order_view(con: sqlite3.Connection, wo: sqlite3.Row) -> dict[str, Any]:
    wo_id = wo["id"]
    checks = json.loads(wo["required_checks_json"])
    change_rows = con.execute(
        "SELECT * FROM change_requests WHERE work_order_id=? ORDER BY id ASC", (wo_id,)
    ).fetchall()
    change_history = [_change_request_view(r) for r in change_rows]
    open_cr = None
    if wo["current_change_request_id"] is not None:
        row = con.execute(
            "SELECT * FROM change_requests WHERE id=? AND work_order_id=?",
            (wo["current_change_request_id"], wo_id),
        ).fetchone()
        if row is not None and row["resolved_at"] is None:
            open_cr = _change_request_view(row)

    cand_row = con.execute(
        """SELECT * FROM runs WHERE work_order_id=? AND role='candidate'
           AND commit_sha=? AND test_revision=? ORDER BY rowid DESC LIMIT 1""",
        (wo_id, wo["candidate_sha"], wo["test_revision"]),
    ).fetchone()
    base_row = con.execute(
        "SELECT * FROM runs WHERE work_order_id=? AND role='baseline' ORDER BY rowid DESC LIMIT 1",
        (wo_id,),
    ).fetchone()

    cand_checks: dict[str, dict[str, Any]] = {}
    if cand_row is not None and cand_row["result_json"]:
        for c in json.loads(cand_row["result_json"]).get("checks", []):
            cand_checks[c["name"]] = c

    req_view = []
    for c in checks:
        seen = cand_checks.get(c["name"])
        if seen is not None:
            status = seen.get("status", "failed")
        elif cand_row is not None and cand_row["status"] in ("queued", "running"):
            status = "running" if cand_row["status"] == "running" else "pending"
        else:
            status = "pending"
        req_view.append({"name": c["name"], "status": status})

    baseline = _run_view(base_row)
    if baseline is not None:
        baseline["matches_current_revision"] = (
            base_row["test_revision"] == wo["test_revision"] and base_row["commit_sha"] == wo["baseline_sha"]
        )
    candidate = _run_view(cand_row)
    history = _approval_history(con, wo_id, wo["current_approval_id"])
    return {
        "id": wo_id,
        "repo": wo["repo"],
        "baseline_sha": wo["baseline_sha"],
        "candidate_sha": wo["candidate_sha"],
        "test_revision": wo["test_revision"],
        "required_checks": req_view,
        "required_checks_digest": wo["checks_digest"],
        "evidence_digest": wo["evidence_digest"],
        "approval_state": wo["approval_state"],
        "decision_reason": wo["decision_reason"],
        "current_approval_id": wo["current_approval_id"],
        "baseline": baseline,
        "candidate": candidate,
        "approval_history": history,
        "change_request": open_cr if wo["approval_state"] == "changes_requested" else None,
        "change_requests": [c for c in change_history if c is not None],
        "updated_at": wo["updated_at"],
    }


# ---------------------------------------------------------------------------
# Operations
# ---------------------------------------------------------------------------

def create_work_order(store: Store, payload: dict[str, Any]) -> dict[str, Any]:
    required = ("id", "repo", "baseline_sha", "candidate_sha", "test_files", "required_checks")
    missing = [k for k in required if k not in payload]
    if missing:
        raise ApiError(400, "bad_request", detail=f"missing fields: {', '.join(missing)}")
    try:
        test_rev = payload.get("test_revision") or test_revision_for(payload["test_files"])
        if test_rev != test_revision_for(payload["test_files"]):
            raise ApiError(400, "bad_request", detail="test_revision must be test_revision_for(test_files)")
        cdig = checks_digest(payload["required_checks"])
        now = _now()
        with store.tx() as con:
            if con.execute("SELECT 1 FROM work_orders WHERE id=?", (payload["id"],)).fetchone():
                raise ApiError(409, "work_order_exists", detail=payload["id"])
            con.execute(
                """INSERT INTO work_orders
                   (id, repo, baseline_sha, candidate_sha, test_revision, test_files_json,
                    required_checks_json, checks_digest, approval_state, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?, 'none', ?, ?)""",
                (
                    payload["id"], payload["repo"], payload["baseline_sha"], payload["candidate_sha"],
                    test_rev, _canon(payload["test_files"]), _canon(payload["required_checks"]),
                    cdig, now, now,
                ),
            )
            wo = con.execute("SELECT * FROM work_orders WHERE id=?", (payload["id"],)).fetchone()
            return _work_order_view(con, wo)
    except sqlite3.IntegrityError as exc:
        raise ApiError(409, "conflict", detail=str(exc)) from exc


def get_work_order(store: Store, wo_id: str) -> dict[str, Any]:
    with store.tx() as con:
        wo = con.execute("SELECT * FROM work_orders WHERE id=?", (wo_id,)).fetchone()
        if wo is None:
            raise ApiError(404, "work_order_not_found", detail=wo_id)
        return _work_order_view(con, wo)


def update_revision(store: Store, wo_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    with store.tx() as con:
        wo = con.execute("SELECT * FROM work_orders WHERE id=?", (wo_id,)).fetchone()
        if wo is None:
            raise ApiError(404, "work_order_not_found", detail=wo_id)
        old = dict(wo)
        test_files = payload.get("test_files", json.loads(old["test_files_json"]))
        test_rev = payload.get("test_revision", old["test_revision"])
        if test_rev != test_revision_for(test_files):
            raise ApiError(400, "bad_request", detail="test_revision must be test_revision_for(test_files)")
        candidate_sha = payload.get("candidate_sha", old["candidate_sha"])
        baseline_sha = payload.get("baseline_sha", old["baseline_sha"])
        checks = payload.get("required_checks", json.loads(old["required_checks_json"]))
        cdig = checks_digest(checks)

        reasons = []
        if candidate_sha != old["candidate_sha"]:
            reasons.append("candidate_changed")
        if test_rev != old["test_revision"]:
            reasons.append("test_revision_changed")
        if cdig != old["checks_digest"]:
            reasons.append("required_checks_changed")

        superseded: list[dict[str, Any]] = []
        now = _now()
        if reasons and old["current_approval_id"] is not None:
            approval_id = old["current_approval_id"]
            existing = con.execute(
                "SELECT 1 FROM approval_supersessions WHERE approval_id=?", (approval_id,)
            ).fetchone()
            if existing is None:
                con.execute(
                    """INSERT INTO approval_supersessions
                       (approval_id, reason, superseded_at, superseded_for_candidate_sha,
                        superseded_for_test_revision, superseded_for_checks_digest)
                       VALUES (?,?,?,?,?,?)""",
                    (approval_id, reasons[0], now, candidate_sha, test_rev, cdig),
                )
            superseded.append({"approval_id": approval_id, "reason": reasons[0], "reasons": reasons})

        evidence_digest = old["evidence_digest"]
        approval_state = old["approval_state"]
        current_approval_id = old["current_approval_id"]
        decision_reason = old["decision_reason"]
        current_change_request_id = old["current_change_request_id"]
        if reasons:
            current_approval_id = None
            evidence_digest = None
            approval_state = "stale" if superseded else "none"
            decision_reason = reasons[0]
            # A revision resolves any open change request; history keeps it.
            con.execute(
                """UPDATE change_requests SET resolved_at=?, resolved_by_candidate_sha=?
                   WHERE work_order_id=? AND resolved_at IS NULL""",
                (now, candidate_sha, wo_id),
            )
            current_change_request_id = None

        con.execute(
            """UPDATE work_orders SET baseline_sha=?, candidate_sha=?, test_revision=?,
               test_files_json=?, required_checks_json=?, checks_digest=?, evidence_digest=?,
               approval_state=?, decision_reason=?, current_approval_id=?,
               current_change_request_id=?, updated_at=? WHERE id=?""",
            (
                baseline_sha, candidate_sha, test_rev, _canon(test_files), _canon(checks), cdig,
                evidence_digest, approval_state, decision_reason, current_approval_id,
                current_change_request_id, now, wo_id,
            ),
        )
        new_wo = con.execute("SELECT * FROM work_orders WHERE id=?", (wo_id,)).fetchone()
        return {"work_order": _work_order_view(con, new_wo), "superseded": superseded, "reasons": reasons}


def create_run(store: Store, wo_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    run_id = payload.get("run_id")
    role = payload.get("role")
    if not run_id or role not in ("baseline", "candidate"):
        raise ApiError(400, "bad_request", detail="run_id and role (baseline|candidate) required")
    with store.tx() as con:
        wo = con.execute("SELECT * FROM work_orders WHERE id=?", (wo_id,)).fetchone()
        if wo is None:
            raise ApiError(404, "work_order_not_found", detail=wo_id)
        commit = wo["baseline_sha"] if role == "baseline" else wo["candidate_sha"]
        now = _now()
        try:
            con.execute(
                """INSERT INTO runs (run_id, work_order_id, role, commit_sha, test_revision,
                   required_checks_json, status, created_at, updated_at)
                   VALUES (?,?,?,?,?,?, 'queued', ?, ?)""",
                (run_id, wo_id, role, commit, wo["test_revision"], wo["required_checks_json"], now, now),
            )
        except sqlite3.IntegrityError as exc:
            raise ApiError(409, "run_exists", detail=str(exc)) from exc
        row = con.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        view = _run_view(row)
        assert view is not None
        return view


def get_run(store: Store, run_id: str) -> dict[str, Any]:
    with store.tx() as con:
        row = con.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if row is None:
            raise ApiError(404, "run_not_found", detail=run_id)
        view = _run_view(row)
        assert view is not None
        return view


def claim(store: Store, run_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    worker_id = payload.get("worker_id")
    lease_seconds = float(payload.get("lease_seconds", 30.0))
    if not worker_id or lease_seconds <= 0:
        raise ApiError(400, "bad_request", detail="worker_id and positive lease_seconds required")
    with store.tx() as con:
        run = con.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if run is None:
            raise ApiError(404, "run_not_found", detail=run_id)
        if run["status"] in ("passed", "failed"):
            raise ApiError(409, "already_completed", detail={"status": run["status"]})
        now = _now()
        if run["status"] == "running" and run["lease_expires_at"] and run["lease_expires_at"] > now:
            raise ApiError(409, "lease_active", detail={"expires_at": run["lease_expires_at"]})
        wo = con.execute("SELECT * FROM work_orders WHERE id=?", (run["work_order_id"],)).fetchone()
        token = int(run["lease_token"]) + 1
        attempt = int(run["attempt"]) + 1
        expires = now + lease_seconds
        con.execute(
            """UPDATE runs SET status='running', lease_owner=?, lease_token=?, lease_expires_at=?,
               attempt=?, updated_at=? WHERE run_id=?""",
            (worker_id, token, expires, attempt, now, run_id),
        )
        return {
            "run_id": run_id,
            "work_order_id": run["work_order_id"],
            "role": run["role"],
            "commit_sha": run["commit_sha"],
            "test_revision": run["test_revision"],
            "test_files": json.loads(wo["test_files_json"]),
            "required_checks": json.loads(wo["required_checks_json"]),
            "repo": wo["repo"],
            "lease_token": token,
            "attempt": attempt,
            "lease_expires_at": expires,
        }


def renew(store: Store, run_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    worker_id = payload.get("worker_id")
    token = payload.get("lease_token")
    lease_seconds = float(payload.get("lease_seconds", 30.0))
    if token is None or lease_seconds <= 0:
        raise ApiError(400, "bad_request", detail="lease_token and positive lease_seconds required")
    with store.tx() as con:
        run = con.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if run is None:
            raise ApiError(404, "run_not_found", detail=run_id)
        now = _now()
        valid = (
            run["status"] == "running"
            and run["lease_owner"] == worker_id
            and int(run["lease_token"]) == int(token)
            and run["lease_expires_at"] is not None
            and run["lease_expires_at"] > now
        )
        if not valid:
            raise ApiError(409, "lease_lost", detail={"status": run["status"]})
        expires = now + lease_seconds
        con.execute("UPDATE runs SET lease_expires_at=?, updated_at=? WHERE run_id=?", (expires, now, run_id))
        return {"run_id": run_id, "lease_token": int(token), "lease_expires_at": expires}


def _supersede_approval(
    con: sqlite3.Connection,
    approval_id: int,
    reason: str,
    now: float,
    *,
    candidate_sha: str | None = None,
    test_revision: str | None = None,
    checks_digest: str | None = None,
    evidence_digest: str | None = None,
) -> bool:
    """Append a supersession record for an approval; never edits the approval row."""
    if con.execute("SELECT 1 FROM approval_supersessions WHERE approval_id=?", (approval_id,)).fetchone() is not None:
        return False
    con.execute(
        """INSERT INTO approval_supersessions
           (approval_id, reason, superseded_at, superseded_for_candidate_sha,
            superseded_for_test_revision, superseded_for_checks_digest,
            superseded_for_evidence_digest)
           VALUES (?,?,?,?,?,?,?)""",
        (approval_id, reason, now, candidate_sha, test_revision, checks_digest, evidence_digest),
    )
    return True


def submit(store: Store, run_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    worker_id = payload.get("worker_id")
    token = payload.get("lease_token")
    result = payload.get("result")
    if token is None or not isinstance(result, dict) or result.get("status") not in ("passed", "failed"):
        raise ApiError(400, "bad_request", detail="lease_token and result.status (passed|failed) required")
    evidence_digest = result.get("evidence_digest")
    if not isinstance(evidence_digest, str) or not evidence_digest:
        raise ApiError(400, "bad_request", detail="result.evidence_digest required")
    with store.tx() as con:
        run = con.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if run is None:
            raise ApiError(404, "run_not_found", detail=run_id)
        now = _now()
        valid = (
            run["status"] == "running"
            and run["lease_owner"] == worker_id
            and int(run["lease_token"]) == int(token)
            and run["lease_expires_at"] is not None
            and run["lease_expires_at"] > now
        )
        if not valid:
            raise ApiError(
                409,
                "lease_lost",
                detail={"status": run["status"], "current_attempt": run["attempt"]},
            )
        con.execute(
            """UPDATE runs SET status=?, result_json=?, evidence_digest=?, updated_at=? WHERE run_id=?""",
            (result["status"], _canon(result), evidence_digest, now, run_id),
        )
        wo = con.execute("SELECT * FROM work_orders WHERE id=?", (run["work_order_id"],)).fetchone()
        fresh = (
            run["role"] == "candidate"
            and run["commit_sha"] == wo["candidate_sha"]
            and run["test_revision"] == wo["test_revision"]
        )
        if fresh:
            current_id = wo["current_approval_id"]
            if result["status"] == "passed":
                if current_id is None:
                    prior_evidence = wo["evidence_digest"]
                    if prior_evidence and prior_evidence != evidence_digest:
                        con.execute(
                            """UPDATE work_orders SET evidence_digest=?, approval_state='pending_review',
                               decision_reason='evidence_changed', updated_at=? WHERE id=?""",
                            (evidence_digest, now, wo["id"]),
                        )
                    else:
                        con.execute(
                            """UPDATE work_orders SET evidence_digest=?, approval_state='pending_review',
                               updated_at=? WHERE id=?""",
                            (evidence_digest, now, wo["id"]),
                        )
                else:
                    active = con.execute("SELECT * FROM approvals WHERE id=?", (current_id,)).fetchone()
                    if active is not None and active["evidence_digest"] == evidence_digest:
                        # Identical evidence retry (same code, tests, output hashes):
                        # the existing approval still binds this evidence.
                        con.execute(
                            "UPDATE work_orders SET evidence_digest=?, approval_state='approved', updated_at=? WHERE id=?",
                            (evidence_digest, now, wo["id"]),
                        )
                    else:
                        # Different evidence for the same code+tests replaces E1:
                        # keep approval #1 in history, require a fresh decision on E2.
                        if active is not None:
                            _supersede_approval(
                                con,
                                active["id"],
                                "evidence_changed",
                                now,
                                candidate_sha=wo["candidate_sha"],
                                test_revision=wo["test_revision"],
                                checks_digest=wo["checks_digest"],
                                evidence_digest=evidence_digest,
                            )
                        con.execute(
                            """UPDATE work_orders SET evidence_digest=?, approval_state='pending_review',
                               decision_reason='evidence_changed', current_approval_id=NULL,
                               updated_at=? WHERE id=?""",
                            (evidence_digest, now, wo["id"]),
                        )
            else:
                if current_id is not None:
                    active = con.execute("SELECT * FROM approvals WHERE id=?", (current_id,)).fetchone()
                    if active is not None:
                        _supersede_approval(
                            con,
                            active["id"],
                            "evidence_changed",
                            now,
                            candidate_sha=wo["candidate_sha"],
                            test_revision=wo["test_revision"],
                            checks_digest=wo["checks_digest"],
                            evidence_digest=evidence_digest,
                        )
                    con.execute(
                        """UPDATE work_orders SET evidence_digest=?, approval_state='stale',
                           decision_reason='evidence_changed', current_approval_id=NULL,
                           updated_at=? WHERE id=?""",
                        (evidence_digest, now, wo["id"]),
                    )
                else:
                    con.execute(
                        """UPDATE work_orders SET evidence_digest=?, approval_state=?, updated_at=?
                           WHERE id=?""",
                        (
                            evidence_digest,
                            "stale" if wo["approval_state"] == "stale" else "none",
                            now,
                            wo["id"],
                        ),
                    )
        return {"run_id": run_id, "status": result["status"], "evidence_digest": evidence_digest}


def approve(store: Store, wo_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    missing = [k for k in _APPROVE_FIELDS if k not in payload]
    if missing:
        raise ApiError(400, "bad_request", detail=f"missing fields: {', '.join(missing)}")
    with store.tx() as con:
        wo = con.execute("SELECT * FROM work_orders WHERE id=?", (wo_id,)).fetchone()
        if wo is None:
            raise ApiError(404, "work_order_not_found", detail=wo_id)
        if payload["candidate_sha"] != wo["candidate_sha"]:
            raise ApiError(409, "stale", "candidate_changed", detail={"current": wo["candidate_sha"]})
        if payload["test_revision"] != wo["test_revision"]:
            raise ApiError(409, "stale", "test_revision_changed", detail={"current": wo["test_revision"]})
        if not wo["evidence_digest"] or payload["evidence_digest"] != wo["evidence_digest"]:
            raise ApiError(409, "stale", "evidence_stale", detail={"current": wo["evidence_digest"]})
        cand = con.execute(
            """SELECT * FROM runs WHERE work_order_id=? AND role='candidate'
               AND commit_sha=? AND test_revision=? ORDER BY rowid DESC LIMIT 1""",
            (wo_id, wo["candidate_sha"], wo["test_revision"]),
        ).fetchone()
        if (
            cand is None
            or cand["status"] != "passed"
            or cand["evidence_digest"] != payload["evidence_digest"]
        ):
            raise ApiError(409, "stale", "fresh_evidence_required", detail={"candidate_status": cand["status"] if cand else None})
        if wo["current_approval_id"] is not None:
            existing = con.execute("SELECT * FROM approvals WHERE id=?", (wo["current_approval_id"],)).fetchone()
            return {"approval_id": existing["id"], "idempotent": True, "work_order": _work_order_view(con, wo)}
        now = _now()
        cur = con.execute(
            """INSERT INTO approvals (work_order_id, candidate_sha, test_revision, evidence_digest, checks_digest, created_at)
               VALUES (?,?,?,?,?,?)""",
            (wo_id, wo["candidate_sha"], wo["test_revision"], wo["evidence_digest"], wo["checks_digest"], now),
        )
        new_id = int(cur.lastrowid)
        con.execute(
            """UPDATE change_requests SET resolved_at=?, resolved_by_candidate_sha=?
               WHERE work_order_id=? AND resolved_at IS NULL""",
            (now, wo["candidate_sha"], wo_id),
        )
        con.execute(
            """UPDATE work_orders SET current_approval_id=?, approval_state='approved',
               decision_reason=NULL, current_change_request_id=NULL, updated_at=? WHERE id=?""",
            (new_id, now, wo_id),
        )
        new_wo = con.execute("SELECT * FROM work_orders WHERE id=?", (wo_id,)).fetchone()
        return {"approval_id": new_id, "idempotent": False, "work_order": _work_order_view(con, new_wo)}


def request_changes(store: Store, wo_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    missing = [k for k in _APPROVE_FIELDS if k not in payload]
    if missing:
        raise ApiError(400, "bad_request", detail=f"missing fields: {', '.join(missing)}")
    comment_raw = payload.get("comment")
    if not isinstance(comment_raw, str) or not comment_raw.strip():
        raise ApiError(400, "comment_required", detail="comment must be non-empty after trim")
    comment = comment_raw.strip()
    if len(comment) > 4000:
        raise ApiError(400, "comment_invalid", detail="comment must be <= 4000 characters")
    with store.tx() as con:
        wo = con.execute("SELECT * FROM work_orders WHERE id=?", (wo_id,)).fetchone()
        if wo is None:
            raise ApiError(404, "work_order_not_found", detail=wo_id)
        if payload["candidate_sha"] != wo["candidate_sha"]:
            raise ApiError(409, "stale", "candidate_changed", detail={"current": wo["candidate_sha"]})
        if payload["test_revision"] != wo["test_revision"]:
            raise ApiError(409, "stale", "test_revision_changed", detail={"current": wo["test_revision"]})
        if not wo["evidence_digest"] or payload["evidence_digest"] != wo["evidence_digest"]:
            raise ApiError(409, "stale", "evidence_stale", detail={"current": wo["evidence_digest"]})
        cand = con.execute(
            """SELECT * FROM runs WHERE work_order_id=? AND role='candidate'
               AND commit_sha=? AND test_revision=? ORDER BY rowid DESC LIMIT 1""",
            (wo_id, wo["candidate_sha"], wo["test_revision"]),
        ).fetchone()
        if cand is None or cand["evidence_digest"] != payload["evidence_digest"]:
            raise ApiError(
                409,
                "stale",
                "fresh_evidence_required",
                detail={"candidate_status": cand["status"] if cand else None},
            )
        now = _now()
        if wo["current_approval_id"] is not None:
            active = con.execute(
                "SELECT * FROM approvals WHERE id=?", (wo["current_approval_id"],)
            ).fetchone()
            if active is not None:
                _supersede_approval(
                    con,
                    active["id"],
                    "changes_requested",
                    now,
                    candidate_sha=wo["candidate_sha"],
                    test_revision=wo["test_revision"],
                    checks_digest=wo["checks_digest"],
                    evidence_digest=wo["evidence_digest"],
                )
        # A newer request supersedes an older open request on the same tuple; keep history.
        con.execute(
            """UPDATE change_requests SET resolved_at=?, resolved_by_candidate_sha=?
               WHERE work_order_id=? AND resolved_at IS NULL""",
            (now, wo["candidate_sha"], wo_id),
        )
        cur = con.execute(
            """INSERT INTO change_requests
               (work_order_id, candidate_sha, test_revision, evidence_digest, comment, created_at)
               VALUES (?,?,?,?,?,?)""",
            (
                wo_id,
                wo["candidate_sha"],
                wo["test_revision"],
                wo["evidence_digest"],
                comment,
                now,
            ),
        )
        cr_id = int(cur.lastrowid)
        con.execute(
            """UPDATE work_orders SET approval_state='changes_requested',
               decision_reason='changes_requested', current_approval_id=NULL,
               current_change_request_id=?, updated_at=? WHERE id=?""",
            (cr_id, now, wo_id),
        )
        new_wo = con.execute("SELECT * FROM work_orders WHERE id=?", (wo_id,)).fetchone()
        return {
            "decision": {
                "id": cr_id,
                "kind": "request_changes",
                "comment": comment,
                "candidate_sha": wo["candidate_sha"],
                "test_revision": wo["test_revision"],
                "evidence_digest": wo["evidence_digest"],
                "created_at": now,
            },
            "work_order": _work_order_view(con, new_wo),
        }


_VALID_STATES = {"none", "pending_review", "approved", "stale", "changes_requested"}


def review_queue(store: Store, raw_query: dict[str, list[str]]) -> dict[str, Any]:
    states_param = (raw_query.get("approval_state") or ["pending_review"])[0]
    states = [s.strip() for s in states_param.split(",") if s.strip()]
    if not states or any(s not in _VALID_STATES for s in states):
        raise ApiError(400, "bad_request", detail=f"unknown approval_state in {states_param!r}")
    try:
        limit = int((raw_query.get("limit") or ["50"])[0])
    except ValueError as exc:
        raise ApiError(400, "bad_request", detail="limit must be an integer") from exc
    if limit < 1 or limit > 200:
        raise ApiError(400, "bad_request", detail="limit must be 1..200")
    cursor_raw = (raw_query.get("cursor") or [""])[0]
    offset = 0
    if cursor_raw:
        try:
            token = base64.urlsafe_b64decode(cursor_raw + "=" * (-len(cursor_raw) % 4)).decode()
            prefix, _, value = token.partition(":")
            if prefix != "o":
                raise ValueError("bad prefix")
            offset = int(value)
            if offset < 0:
                raise ValueError("negative")
        except Exception as exc:  # noqa: BLE001
            raise ApiError(400, "bad_cursor") from exc
    placeholders = ",".join("?" for _ in states)
    with store.tx() as con:
        rows = con.execute(
            f"""SELECT * FROM work_orders WHERE approval_state IN ({placeholders})
                ORDER BY updated_at DESC, id ASC LIMIT ? OFFSET ?""",
            (*states, limit + 1, offset),
        ).fetchall()
    has_more = len(rows) > limit
    rows = rows[:limit]
    items = []
    with store.tx() as con:
        for wo in rows:
            checks = json.loads(wo["required_checks_json"])
            cand = con.execute(
                """SELECT * FROM runs WHERE work_order_id=? AND role='candidate'
                   AND commit_sha=? AND test_revision=? ORDER BY rowid DESC LIMIT 1""",
                (wo["id"], wo["candidate_sha"], wo["test_revision"]),
            ).fetchone()
            known: dict[str, str] = {}
            if cand is not None and cand["result_json"]:
                for c in json.loads(cand["result_json"]).get("checks", []):
                    known[c["name"]] = c.get("status", "")
            items.append(
                {
                    "work_order_id": wo["id"],
                    "repo": wo["repo"],
                    "candidate_sha": wo["candidate_sha"],
                    "test_revision": wo["test_revision"],
                    "evidence_digest": wo["evidence_digest"],
                    "approval_state": wo["approval_state"],
                    "decision_reason": wo["decision_reason"],
                    "required_checks_summary": {
                        "required": len(checks),
                        "passed": sum(1 for c in checks if known.get(c["name"]) == "passed"),
                        "failed": sum(1 for c in checks if known.get(c["name"]) == "failed"),
                    },
                    "updated_at": wo["updated_at"],
                }
            )
    next_cursor = None
    if has_more:
        raw_cursor = f"o:{offset + limit}".encode()
        next_cursor = base64.urlsafe_b64encode(raw_cursor).decode().rstrip("=")
    return {"items": items, "next_cursor": next_cursor}


def review_diff(store: Store, wo_id: str, raw_query: dict[str, list[str]]) -> dict[str, Any]:
    try:
        max_bytes = int((raw_query.get("max_bytes") or ["262144"])[0])
    except ValueError as exc:
        raise ApiError(400, "bad_request", detail="max_bytes must be an integer") from exc
    if max_bytes < 1:
        raise ApiError(400, "bad_request", detail="max_bytes must be positive")
    with store.tx() as con:
        wo = con.execute("SELECT * FROM work_orders WHERE id=?", (wo_id,)).fetchone()
        if wo is None:
            raise ApiError(404, "work_order_not_found", detail=wo_id)
        repo, base, cand = wo["repo"], wo["baseline_sha"], wo["candidate_sha"]
    proc = subprocess.run(
        ["git", "-C", repo, "diff", "--no-color", "--no-ext-diff", base, cand],
        capture_output=True,
        timeout=30,
        check=False,
    )
    if proc.returncode != 0:
        raise ApiError(409, "diff_unavailable", detail=proc.stderr.decode("utf-8", "replace")[:500])
    full = proc.stdout
    total = len(full)
    truncated = total > max_bytes
    sliced = full[:max_bytes] if truncated else full
    names = subprocess.run(
        ["git", "-C", repo, "diff", "--no-color", "--name-status", base, cand],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    status_map = {"A": "added", "M": "modified", "D": "deleted", "R": "renamed"}
    files = []
    if names.returncode == 0:
        for line in names.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) < 2:
                continue
            code = parts[0][0]
            files.append({"path": parts[-1], "status": status_map.get(code, "modified")})
    return {
        "work_order_id": wo_id,
        "baseline_sha": base,
        "candidate_sha": cand,
        "patch": sliced.decode("utf-8", "replace"),
        "files": files,
        "bytes_total": total,
        "bytes_returned": len(sliced),
        "truncated": truncated,
        "truncation_reason": "max_bytes" if truncated else None,
        "diff_sha256": "sha256:" + hashlib.sha256(full).hexdigest(),
    }


# ---------------------------------------------------------------------------
# HTTP plumbing
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    store: Store

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - quiet
        return

    def _send(self, status: int, payload: Any) -> None:
        data = json.dumps(payload, sort_keys=True).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return {}
        try:
            body = json.loads(self.rfile.read(length))
        except json.JSONDecodeError as exc:
            raise ApiError(400, "bad_json", detail=str(exc)) from exc
        if not isinstance(body, dict):
            raise ApiError(400, "bad_request", detail="body must be a JSON object")
        return body

    def _dispatch(self, method: str) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)
        try:
            if method == "GET":
                if path == "/review/queue":
                    self._send(200, review_queue(self.store, query))
                    return
                if m := re.fullmatch(r"/work_orders/([^/]+)/diff", path):
                    self._send(200, review_diff(self.store, m.group(1), query))
                    return
                if m := re.fullmatch(r"/work_orders/([^/]+)", path):
                    self._send(200, get_work_order(self.store, m.group(1)))
                    return
                if m := re.fullmatch(r"/runs/([^/]+)", path):
                    self._send(200, get_run(self.store, m.group(1)))
                    return
            if method == "POST":
                body = self._body()
                if path == "/work_orders":
                    self._send(201, create_work_order(self.store, body))
                    return
                if m := re.fullmatch(r"/work_orders/([^/]+)/revisions", path):
                    self._send(200, update_revision(self.store, m.group(1), body))
                    return
                if m := re.fullmatch(r"/work_orders/([^/]+)/approve", path):
                    self._send(200, approve(self.store, m.group(1), body))
                    return
                if m := re.fullmatch(r"/work_orders/([^/]+)/request-changes", path):
                    self._send(200, request_changes(self.store, m.group(1), body))
                    return
                if m := re.fullmatch(r"/work_orders/([^/]+)/runs", path):
                    self._send(201, create_run(self.store, m.group(1), body))
                    return
                if m := re.fullmatch(r"/runs/([^/]+)/claim", path):
                    self._send(200, claim(self.store, m.group(1), body))
                    return
                if m := re.fullmatch(r"/runs/([^/]+)/renew", path):
                    self._send(200, renew(self.store, m.group(1), body))
                    return
                if m := re.fullmatch(r"/runs/([^/]+)/submit", path):
                    self._send(200, submit(self.store, m.group(1), body))
                    return
            raise ApiError(404, "not_found", detail=f"{method} {path}")
        except ApiError as exc:
            self._send(exc.status, exc.payload())
        except Exception as exc:  # pragma: no cover - surfaced in tests
            self._send(500, {"error": "internal_error", "detail": repr(exc)})

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")


def create_server(db_path: str | Path, port: int = 0) -> tuple[ThreadingHTTPServer, Store]:
    store = Store(db_path)

    class BoundHandler(Handler):
        pass

    BoundHandler.store = store
    httpd = ThreadingHTTPServer(("127.0.0.1", port), BoundHandler)
    return httpd, store


def main() -> None:
    parser = argparse.ArgumentParser(description="Reference factory queue/review server")
    parser.add_argument("--db", required=True)
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args()
    httpd, _ = create_server(args.db, args.port)
    print(json.dumps({"url": f"http://127.0.0.1:{httpd.server_port}", "db": args.db}), flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
