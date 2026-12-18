#!/usr/bin/env python3
"""Factory runner worker: claim -> materialize clean checkout -> run checks -> submit.

Talks to the queue over HTTP only.  Holds a fencing lease token and renews it
while running; if the lease is lost, it refuses to submit.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from client import ApiError, Client  # noqa: E402


def canon(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def materialize(repo: str, commit_sha: str, dest: Path) -> None:
    """Clean checkout of the exact commit; never reuses a dirty worktree."""
    archive = subprocess.run(
        ["git", "-C", repo, "archive", "--format=tar", commit_sha],
        capture_output=True,
        check=False,
    )
    if archive.returncode != 0:
        raise RuntimeError(
            f"git archive {commit_sha} failed: {archive.stderr.decode('utf-8', 'replace')}"
        )
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tf:
        tf.extractall(dest, filter="data")


def write_test_files(dest: Path, test_files: list[dict[str, str]]) -> None:
    root = dest.resolve()
    for tf in test_files:
        rel = Path(tf["path"])
        if rel.is_absolute() or ".." in rel.parts:
            raise ValueError(f"unsafe test path: {rel}")
        target = (root / rel).resolve()
        if root not in target.parents and target != root:
            raise ValueError(f"test path escapes checkout: {rel}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(tf["content"], encoding="utf-8")


def run_required_checks(claim: dict[str, Any], checkout: Path) -> dict[str, Any]:
    check_results: list[dict[str, Any]] = []
    all_ok = True
    for check in claim["required_checks"]:
        cwd = checkout / check.get("cwd", "")
        proc = subprocess.run(
            check["argv"],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=float(check.get("timeout", 120)),
            check=False,
        )
        ok = proc.returncode == 0
        all_ok = all_ok and ok
        combined = proc.stdout + "\x00" + proc.stderr
        check_results.append(
            {
                "name": check["name"],
                "status": "passed" if ok else "failed",
                "exit_code": proc.returncode,
                "output_sha256": hashlib.sha256(combined.encode("utf-8", "replace")).hexdigest(),
                "output_tail": combined[-3000:],
            }
        )
    basis = {
        "role": claim["role"],
        "commit_sha": claim["commit_sha"],
        "test_revision": claim["test_revision"],
        "checks": [
            {
                "name": c["name"],
                "status": c["status"],
                "exit_code": c["exit_code"],
                "output_sha256": c["output_sha256"],
            }
            for c in check_results
        ],
    }
    return {
        "status": "passed" if all_ok else "failed",
        "checks": check_results,
        "evidence_digest": "sha256:" + hashlib.sha256(canon(basis).encode()).hexdigest(),
        "evidence_basis": basis,
    }


def emit(event: dict[str, Any]) -> None:
    print(json.dumps(event, sort_keys=True), flush=True)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Factory fixture runner worker")
    parser.add_argument("--server", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--worker-id", required=True)
    parser.add_argument("--lease-seconds", type=float, default=5.0)
    parser.add_argument(
        "--hold-seconds",
        type=float,
        default=0.0,
        help="test-only: hold the claimed run open (simulates a worker busy/stalled mid-run)",
    )
    parser.add_argument("--state-file", default="")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    client = Client(args.server)
    try:
        claim = client.claim(args.run_id, args.worker_id, args.lease_seconds)
    except ApiError as exc:
        emit({"event": "claim_failed", "status": exc.status, "error": exc.code, "reason": exc.reason})
        return 2

    token = int(claim["lease_token"])
    emit(
        {
            "event": "claimed",
            "run_id": claim["run_id"],
            "worker_id": args.worker_id,
            "lease_token": token,
            "attempt": claim["attempt"],
            "role": claim["role"],
            "commit_sha": claim["commit_sha"],
            "test_revision": claim["test_revision"],
        }
    )
    if args.state_file:
        Path(args.state_file).write_text(
            json.dumps(
                {
                    "run_id": claim["run_id"],
                    "worker_id": args.worker_id,
                    "lease_token": token,
                    "attempt": claim["attempt"],
                }
            ),
            encoding="utf-8",
        )

    stop = threading.Event()
    lease_lost = threading.Event()

    def heartbeat() -> None:
        interval = max(0.05, min(1.0, args.lease_seconds / 3.0))
        while not stop.wait(interval):
            try:
                client.renew(args.run_id, args.worker_id, token, args.lease_seconds)
            except ApiError as exc:
                if exc.code == "lease_lost":
                    lease_lost.set()
                    return
                if exc.status == 404:
                    lease_lost.set()
                    return

    threading.Thread(target=heartbeat, daemon=True).start()
    result: dict[str, Any]
    try:
        if args.hold_seconds > 0:
            time.sleep(args.hold_seconds)
            result = {
                "status": "failed",
                "checks": [],
                "evidence_digest": "sha256:" + hashlib.sha256(b"hold-expired").hexdigest(),
            }
        else:
            with tempfile.TemporaryDirectory(prefix="factory-runner-") as td:
                checkout = Path(td)
                materialize(claim["repo"], claim["commit_sha"], checkout)
                write_test_files(checkout, claim["test_files"])
                result = run_required_checks(claim, checkout)
        if lease_lost.is_set():
            emit({"event": "lease_lost_local", "run_id": args.run_id})
            return 3
        submitted = client.submit(args.run_id, args.worker_id, token, result)
        emit(
            {
                "event": "submitted",
                "run_id": args.run_id,
                "worker_id": args.worker_id,
                "status": submitted["status"],
                "evidence_digest": submitted["evidence_digest"],
                "checks": [
                    {"name": c["name"], "status": c["status"], "exit_code": c["exit_code"]}
                    for c in result.get("checks", [])
                ],
            }
        )
        return 0
    except ApiError as exc:
        emit(
            {
                "event": "submit_rejected" if exc.code == "lease_lost" else "worker_error",
                "run_id": args.run_id,
                "status": exc.status,
                "error": exc.code,
                "reason": exc.reason,
            }
        )
        return 4 if exc.code == "lease_lost" else 1
    finally:
        stop.set()


if __name__ == "__main__":
    raise SystemExit(main())
