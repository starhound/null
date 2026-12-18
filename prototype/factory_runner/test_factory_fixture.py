#!/usr/bin/env python3
"""Headless acceptance fixture for the factory runner + approval contract.

1. Lease fencing: kill a worker mid-run, another worker reclaims after lease
   expiry, the old worker's token can never submit or renew again.
2. Real Null regression fixture: same pinned regression test judged against
   baseline 7d1cd99 (fails) and candidate 9c8d7cb (passes), approval attached
   to (candidate_sha, test_revision, evidence_digest); changing only the test
   revision keeps the candidate SHA but stales the approval with history kept;
   changing the candidate does the same; stale-tab approvals are rejected
   atomically.

Run:  python3 test_factory_fixture.py
"""

from __future__ import annotations

import contextlib
import json
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from client import ApiError, Client  # noqa: E402
from server import create_server, test_revision_for  # noqa: E402


def git(*args: str) -> str:
    proc = subprocess.run(["git", "-C", str(REPO), *args], capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def short_sha(rev: str) -> str:
    return git("rev-parse", "--verify", f"{rev}^{{commit}}")


@contextlib.contextmanager
def running_server(db_path: Path):
    httpd, _ = create_server(db_path)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_port}"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2)


def run_worker(
    url: str,
    run_id: str,
    worker_id: str,
    lease_seconds: float = 5.0,
    env: dict[str, str] | None = None,
    *extra: str,
) -> subprocess.CompletedProcess[str]:
    merged_env = None
    if env:
        import os

        merged_env = {**os.environ, **env}
    return subprocess.run(
        [
            sys.executable,
            str(HERE / "worker.py"),
            "--server",
            url,
            "--run-id",
            run_id,
            "--worker-id",
            worker_id,
            "--lease-seconds",
            str(lease_seconds),
            *extra,
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env=merged_env,
    )


def worker_events(proc: subprocess.CompletedProcess[str]) -> list[dict]:
    out = []
    for line in proc.stdout.splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return out


def wait_for_json_file(path: Path, timeout: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            try:
                return json.loads(path.read_text())
            except json.JSONDecodeError:
                pass
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {path}")


def assert_api_error(fn, *, status: int, reason: str | None = None, code: str | None = None) -> ApiError:
    try:
        fn()
    except ApiError as exc:
        assert exc.status == status, (exc.status, exc.payload)
        if reason is not None:
            assert exc.reason == reason, (exc.reason, exc.payload)
        if code is not None:
            assert exc.code == code, (exc.code, exc.payload)
        return exc
    raise AssertionError(f"expected ApiError {status} {reason or code}, call succeeded")


# ---------------------------------------------------------------------------
# 1. lease fencing
# ---------------------------------------------------------------------------

def test_lease_fencing() -> list[str]:
    notes = []
    with tempfile.TemporaryDirectory() as td:
        tdir = Path(td)
        with running_server(tdir / "queue.db") as url:
            client = Client(url)
            empty_tests = []
            real_sha = short_sha("9c8d7cb")
            wo = client.create_work_order(
                {
                    "id": "wo-lease",
                    "repo": str(REPO),
                    "baseline_sha": real_sha,
                    "candidate_sha": real_sha,
                    "test_files": empty_tests,
                    "test_revision": test_revision_for(empty_tests),
                    "required_checks": [
                        {"name": "noop", "cwd": ".", "argv": [sys.executable, "-c", "print('ok')"]}
                    ],
                }
            )
            run_id = "run-lease-1"
            client.create_run(wo["id"], {"run_id": run_id, "role": "candidate"})

            state_file = tdir / "worker_a.json"
            worker_a = subprocess.Popen(
                [
                    sys.executable,
                    str(HERE / "worker.py"),
                    "--server", url,
                    "--run-id", run_id,
                    "--worker-id", "worker-a",
                    "--lease-seconds", "1.0",
                    "--hold-seconds", "30",
                    "--state-file", str(state_file),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            state = wait_for_json_file(state_file)
            assert state["lease_token"] == 1 and state["attempt"] == 1, state
            worker_a.kill()
            worker_a.wait(timeout=5)
            notes.append("worker-a claimed (token 1) then was SIGKILLed mid-run")

            # While the dead worker's lease is still live nobody else may claim.
            assert_api_error(
                lambda: client.claim(run_id, "worker-b", 2.0), status=409, code="lease_active"
            )

            time.sleep(1.15)  # let worker-a's lease expire
            proc_b = run_worker(url, run_id, "worker-b", 2.0)
            assert proc_b.returncode == 0, (proc_b.returncode, proc_b.stdout, proc_b.stderr)
            events = worker_events(proc_b)
            claimed_b = [e for e in events if e["event"] == "claimed"][0]
            submitted_b = [e for e in events if e["event"] == "submitted"][0]
            assert claimed_b["attempt"] == 2 and claimed_b["lease_token"] == 2, claimed_b
            assert submitted_b["status"] == "passed", submitted_b
            b_evidence = submitted_b["evidence_digest"]
            notes.append("worker-b reclaimed after expiry (attempt 2, token 2) and submitted passed")

            # The dead worker's token is fenced off: no renew, no passed submit.
            stale_token = state["lease_token"]
            assert_api_error(
                lambda: client.renew(run_id, "worker-a", stale_token, 2.0),
                status=409,
                code="lease_lost",
            )
            assert_api_error(
                lambda: client.submit(
                    run_id,
                    "worker-a",
                    stale_token,
                    {
                        "status": "passed",
                        "checks": [],
                        "evidence_digest": "sha256:" + "0" * 64,
                    },
                ),
                status=409,
                code="lease_lost",
            )
            run = client.get_run(run_id)
            assert run["status"] == "passed", run
            assert run["evidence_digest"] == b_evidence, run
            assert run["attempt"] == 2, run
            notes.append("stale worker-a token rejected for renew + submit (409 lease_lost); run stayed worker-b's result")

            # Live holder can renew; another worker still cannot steal it.
            client.create_run(wo["id"], {"run_id": "run-lease-2", "role": "candidate"})
            claim_c = client.claim("run-lease-2", "worker-c", 10.0)
            old_expiry = claim_c["lease_expires_at"]
            renewed = client.renew("run-lease-2", "worker-c", claim_c["lease_token"], 30.0)
            assert renewed["lease_expires_at"] > old_expiry
            assert_api_error(
                lambda: client.renew("run-lease-2", "worker-d", claim_c["lease_token"], 10.0),
                status=409,
                code="lease_lost",
            )
            assert_api_error(
                lambda: client.claim("run-lease-2", "worker-d", 10.0), status=409, code="lease_active"
            )
            notes.append("live lease renewal extends expiry and rejects wrong-holder/stale tokens")
    return notes


# ---------------------------------------------------------------------------
# 2. real Null regression fixture + stale approval history
# ---------------------------------------------------------------------------

def test_approval_e2e_fixture() -> list[str]:
    notes: list[str] = []
    baseline = short_sha("7d1cd99")
    candidate = short_sha("9c8d7cb")
    other_code = short_sha("7418f9b")
    assert candidate != baseline and other_code not in (baseline, candidate)

    test_path = "prototype/shell_session/test_input_handoff.py"
    test_r1 = git("show", f"{candidate}:{test_path}")
    test_r2 = test_r1 + "\n# test revision R2: same candidate, changed pinned test revision\n"
    files_r1 = [{"path": test_path, "content": test_r1}]
    files_r2 = [{"path": test_path, "content": test_r2}]
    rev_r1 = test_revision_for(files_r1)
    rev_r2 = test_revision_for(files_r2)
    assert rev_r1 != rev_r2

    check = {
        "name": "scanner_preserves_other_osc",
        "cwd": "prototype/shell_session",
        "argv": [
            sys.executable,
            "-c",
            "import sys; sys.path.insert(0, '.'); import test_input_handoff as t; "
            "t.test_scanner_preserves_other_osc(); print('SCANNER_TEST_OK')",
        ],
        "timeout": 30,
    }

    with tempfile.TemporaryDirectory() as td:
        with running_server(Path(td) / "queue.db") as url:
            client = Client(url)
            wo_id = "wo-null-scanner-regression"
            wo = client.create_work_order(
                {
                    "id": wo_id,
                    "repo": str(REPO),
                    "baseline_sha": baseline,
                    "candidate_sha": candidate,
                    "test_files": files_r1,
                    "test_revision": rev_r1,
                    "required_checks": [check],
                }
            )
            assert wo["candidate_sha"] == candidate and wo["test_revision"] == rev_r1

            # ---- baseline run: pinned test R1 against baseline 7d1cd99 ----
            client.create_run(wo_id, {"run_id": "baseline-r1", "role": "baseline"})
            pb = run_worker(url, "baseline-r1", "baseline-worker")
            assert pb.returncode == 0, (pb.returncode, pb.stdout, pb.stderr)
            wo = client.get_work_order(wo_id)
            base = wo["baseline"]
            assert base is not None and base["status"] == "failed", base
            base_check = base["result"]["checks"][0]
            assert base_check["status"] == "failed" and base_check["exit_code"] != 0
            assert "AssertionError" in base_check["output_tail"], base_check["output_tail"][-400:]
            assert wo["candidate"] is None and wo["approval_state"] == "none"
            notes.append(
                f"baseline {baseline[:7]} + test {rev_r1[:19]}…: failed (exit {base_check['exit_code']}), "
                "recorded separately from candidate"
            )

            # ---- candidate run R1: passes ----
            client.create_run(wo_id, {"run_id": "candidate-r1", "role": "candidate"})
            pc = run_worker(url, "candidate-r1", "candidate-worker")
            assert pc.returncode == 0, (pc.returncode, pc.stdout, pc.stderr)
            wo = client.get_work_order(wo_id)
            assert wo["candidate"] is not None and wo["candidate"]["status"] == "passed", wo["candidate"]
            ev1 = wo["evidence_digest"]
            assert ev1 and ev1.startswith("sha256:"), ev1
            assert [c["status"] for c in wo["required_checks"]] == ["passed"], wo["required_checks"]
            assert wo["approval_state"] == "pending_review", wo["approval_state"]
            assert wo["baseline"]["status"] == "failed", "baseline evidence changed"
            assert wo["baseline"]["evidence_digest"] != ev1
            notes.append(f"candidate {candidate[:7]} + test R1: passed, evidence {ev1[:19]}…, state pending_review")

            # stale evidence digest is rejected even before approval exists
            assert_api_error(
                lambda: client.approve(
                    wo_id,
                    {"candidate_sha": candidate, "test_revision": rev_r1, "evidence_digest": "sha256:" + "f" * 64},
                ),
                status=409,
                reason="evidence_stale",
            )

            approved = client.approve(
                wo_id,
                {"candidate_sha": candidate, "test_revision": rev_r1, "evidence_digest": ev1},
            )
            approval_1 = approved["approval_id"]
            wo = client.get_work_order(wo_id)
            assert wo["approval_state"] == "approved" and wo["current_approval_id"] == approval_1
            hist = wo["approval_history"]
            assert len(hist) == 1 and hist[0]["state"] == "active", hist
            old_snapshot = {
                "id": hist[0]["id"],
                "candidate_sha": hist[0]["candidate_sha"],
                "test_revision": hist[0]["test_revision"],
                "evidence_digest": hist[0]["evidence_digest"],
            }
            notes.append(f"approved as #{approval_1} binding candidate+test_revision+evidence")

            # ---- change ONLY the test revision; candidate SHA stays 9c8d7cb ----
            upd = client.update_revision(
                wo_id,
                {"test_files": files_r2, "test_revision": rev_r2, "candidate_sha": candidate},
            )
            assert upd["reasons"] == ["test_revision_changed"], upd["reasons"]
            assert upd["superseded"][0]["approval_id"] == approval_1
            assert upd["superseded"][0]["reason"] == "test_revision_changed"
            wo = client.get_work_order(wo_id)
            assert wo["candidate_sha"] == candidate, "candidate SHA must be unchanged"
            assert wo["test_revision"] == rev_r2
            assert wo["approval_state"] == "stale", wo["approval_state"]
            assert wo["current_approval_id"] is None
            assert wo["evidence_digest"] is None and wo["candidate"] is None
            hist = wo["approval_history"]
            assert len(hist) == 1
            old = hist[0]
            assert old["state"] == "superseded", old
            assert old["supersession_reason"] == "test_revision_changed", old
            assert old["superseded_for"]["test_revision"] == rev_r2, old
            for k, v in old_snapshot.items():
                assert old[k] == v, (k, old[k], v)
            assert wo["baseline"]["status"] == "failed" and wo["baseline"]["matches_current_revision"] is False
            notes.append(
                "test revision changed only → candidate SHA unchanged, approval #%d superseded "
                "(reason test_revision_changed), old record fields intact, state stale" % approval_1
            )

            # old tab: every stale tuple must be refused atomically
            asserts = [
                (
                    {"candidate_sha": candidate, "test_revision": rev_r1, "evidence_digest": ev1},
                    "test_revision_changed",
                ),
                (
                    {"candidate_sha": candidate, "test_revision": rev_r2, "evidence_digest": ev1},
                    "evidence_stale",
                ),
                (
                    {"candidate_sha": baseline, "test_revision": rev_r2, "evidence_digest": ev1},
                    "candidate_changed",
                ),
            ]
            for payload, reason in asserts:
                assert_api_error(lambda p=payload: client.approve(wo_id, p), status=409, reason=reason)
            # approval before fresh evidence exists: even with the new revision label
            assert_api_error(
                lambda: client.approve(
                    wo_id, {"candidate_sha": candidate, "test_revision": rev_r2, "evidence_digest": "sha256:" + "a" * 64}
                ),
                status=409,
                reason="evidence_stale",
            )
            notes.append("old-tab approval attempts rejected (test_revision_changed / evidence_stale / candidate_changed)")

            # ---- fresh candidate run under R2; candidate commit never changed ----
            client.create_run(wo_id, {"run_id": "candidate-r2", "role": "candidate"})
            pc2 = run_worker(url, "candidate-r2", "candidate-worker-2")
            assert pc2.returncode == 0, (pc2.returncode, pc2.stdout, pc2.stderr)
            wo = client.get_work_order(wo_id)
            assert wo["candidate"]["run_id"] == "candidate-r2"
            assert wo["candidate"]["commit_sha"] == candidate, wo["candidate"]["commit_sha"]
            assert wo["candidate"]["status"] == "passed"
            ev2 = wo["evidence_digest"]
            assert ev2 and ev2 != ev1, (ev2, ev1)
            assert wo["approval_state"] == "pending_review", wo["approval_state"]
            # old evidence digest no longer accepted with fresh label
            assert_api_error(
                lambda: client.approve(
                    wo_id, {"candidate_sha": candidate, "test_revision": rev_r2, "evidence_digest": ev1}
                ),
                status=409,
                reason="evidence_stale",
            )
            approved_2 = client.approve(
                wo_id, {"candidate_sha": candidate, "test_revision": rev_r2, "evidence_digest": ev2}
            )
            approval_2 = approved_2["approval_id"]
            wo = client.get_work_order(wo_id)
            assert approval_2 != approval_1 and wo["approval_state"] == "approved"
            hist = wo["approval_history"]
            assert len(hist) == 2 and hist[0]["id"] == approval_1 and hist[0]["state"] == "superseded"
            assert hist[1]["id"] == approval_2 and hist[1]["state"] == "active"
            assert hist[1]["test_revision"] == rev_r2 and hist[1]["evidence_digest"] == ev2
            notes.append(
                f"fresh R2 evidence {ev2[:19]}… passed and approved as #{approval_2}; #%d still in history" % approval_1
            )

            # ---- change candidate code with tests unchanged -> stale reason candidate_changed ----
            upd2 = client.update_revision(
                wo_id,
                {"candidate_sha": other_code, "test_files": files_r2, "test_revision": rev_r2},
            )
            assert upd2["reasons"] == ["candidate_changed"], upd2["reasons"]
            assert upd2["superseded"][0]["reason"] == "candidate_changed"
            wo = client.get_work_order(wo_id)
            assert wo["approval_state"] == "stale" and wo["evidence_digest"] is None
            hist = wo["approval_history"]
            assert len(hist) == 2
            assert hist[0]["state"] == "superseded" and hist[0]["supersession_reason"] == "test_revision_changed"
            assert hist[1]["state"] == "superseded" and hist[1]["supersession_reason"] == "candidate_changed"
            assert_api_error(
                lambda: client.approve(
                    wo_id, {"candidate_sha": candidate, "test_revision": rev_r2, "evidence_digest": ev2}
                ),
                status=409,
                reason="candidate_changed",
            )
            notes.append(
                f"candidate code changed ({candidate[:7]}→{other_code[:7]}) → approval #{approval_2} superseded "
                "(candidate_changed), history intact"
            )
    return notes


def test_evidence_replacement_and_retry() -> list[str]:
    """Same code + same tests: identical E1 retry keeps approval; new E2 stales it."""
    notes: list[str] = []
    candidate = short_sha("9c8d7cb")
    test_path = "prototype/shell_session/test_input_handoff.py"
    test_content = git("show", f"{candidate}:{test_path}")
    files = [{"path": test_path, "content": test_content}]
    rev = test_revision_for(files)
    check = {
        "name": "scanner_preserves_other_osc",
        "cwd": "prototype/shell_session",
        "argv": [
            sys.executable,
            "-c",
            "import os,sys; sys.path.insert(0, '.'); import test_input_handoff as t; "
            "t.test_scanner_preserves_other_osc(); print('SCANNER_TEST_OK'); "
            "print('RUN_TOKEN=' + os.environ.get('RUN_TOKEN','none'))",
        ],
        "timeout": 30,
    }
    with tempfile.TemporaryDirectory() as td:
        with running_server(Path(td) / "queue.db") as url:
            client = Client(url)
            wo_id = "wo-null-evidence-change"
            client.create_work_order(
                {
                    "id": wo_id,
                    "repo": str(REPO),
                    "baseline_sha": candidate,
                    "candidate_sha": candidate,
                    "test_files": files,
                    "test_revision": rev,
                    "required_checks": [check],
                }
            )

            # Run 1: E1 passes and is approved.
            client.create_run(wo_id, {"run_id": "ev-e1", "role": "candidate"})
            p1 = run_worker(url, "ev-e1", "ev-worker-1", env={"RUN_TOKEN": "alpha"})
            assert p1.returncode == 0, (p1.returncode, p1.stdout, p1.stderr)
            wo = client.get_work_order(wo_id)
            e1 = wo["evidence_digest"]
            assert e1 and wo["approval_state"] == "pending_review", wo["approval_state"]
            approved1 = client.approve(
                wo_id, {"candidate_sha": candidate, "test_revision": rev, "evidence_digest": e1}
            )
            approval_1 = approved1["approval_id"]
            wo = client.get_work_order(wo_id)
            assert wo["approval_state"] == "approved" and wo["current_approval_id"] == approval_1
            old_snapshot = {
                "candidate_sha": candidate,
                "test_revision": rev,
                "evidence_digest": e1,
            }
            notes.append(f"E1 {e1[:19]}… passed and approved as #{approval_1}")

            # Run 2: same code + tests + output hashes -> identical evidence E1.
            client.create_run(wo_id, {"run_id": "ev-identical", "role": "candidate"})
            pi = run_worker(url, "ev-identical", "ev-worker-2", env={"RUN_TOKEN": "alpha"})
            assert pi.returncode == 0, (pi.returncode, pi.stdout, pi.stderr)
            run_i = client.get_run("ev-identical")
            assert run_i["status"] == "passed" and run_i["evidence_digest"] == e1, (
                run_i["evidence_digest"],
                e1,
            )
            wo = client.get_work_order(wo_id)
            assert wo["evidence_digest"] == e1
            assert wo["approval_state"] == "approved", wo["approval_state"]
            assert wo["current_approval_id"] == approval_1
            hist = wo["approval_history"]
            assert len(hist) == 1 and hist[0]["state"] == "active" and hist[0]["id"] == approval_1
            assert hist[0].get("supersession_reason") is None
            notes.append("identical retry (same E1 digest) kept approval #%d active, no history row added" % approval_1)

            # Run 3: same code + tests, different output -> evidence changed to E2.
            client.create_run(wo_id, {"run_id": "ev-e2", "role": "candidate"})
            p2 = run_worker(url, "ev-e2", "ev-worker-3", env={"RUN_TOKEN": "bravo"})
            assert p2.returncode == 0, (p2.returncode, p2.stdout, p2.stderr)
            wo = client.get_work_order(wo_id)
            e2 = wo["evidence_digest"]
            assert e2 and e2 != e1, (e2, e1)
            assert wo["candidate"]["run_id"] == "ev-e2" and wo["candidate"]["status"] == "passed"
            assert wo["approval_state"] == "pending_review", wo["approval_state"]
            assert wo["current_approval_id"] is None
            hist = wo["approval_history"]
            assert len(hist) == 1, hist
            old = hist[0]
            assert old["id"] == approval_1 and old["state"] == "superseded"
            assert old["supersession_reason"] == "evidence_changed", old
            assert old["superseded_for"]["evidence_digest"] == e2, old["superseded_for"]
            for k, v in old_snapshot.items():
                assert old[k] == v, (k, old[k], v)
            notes.append(
                f"E2 {e2[:19]}… (same code+tests) superseded approval #{approval_1}: "
                "reason evidence_changed, old row intact, state pending_review"
            )

            # Old approval click fails; fresh click on E2 succeeds without re-running checks.
            assert_api_error(
                lambda: client.approve(
                    wo_id, {"candidate_sha": candidate, "test_revision": rev, "evidence_digest": e1}
                ),
                status=409,
                reason="evidence_stale",
            )
            approved2 = client.approve(
                wo_id, {"candidate_sha": candidate, "test_revision": rev, "evidence_digest": e2}
            )
            approval_2 = approved2["approval_id"]
            wo = client.get_work_order(wo_id)
            assert approval_2 != approval_1 and wo["approval_state"] == "approved"
            hist = wo["approval_history"]
            assert len(hist) == 2
            assert hist[0]["id"] == approval_1 and hist[0]["state"] == "superseded"
            assert hist[0]["supersession_reason"] == "evidence_changed"
            assert hist[1]["id"] == approval_2 and hist[1]["state"] == "active"
            assert hist[1]["evidence_digest"] == e2
            notes.append(f"approval of E1 rejected (409 evidence_stale); E2 approved as #{approval_2}")
    return notes


def main() -> int:
    failed = 0
    tests = [
        ("test_lease_fencing", test_lease_fencing),
        ("test_approval_e2e_fixture", test_approval_e2e_fixture),
        ("test_evidence_replacement_and_retry", test_evidence_replacement_and_retry),
    ]
    for name, fn in tests:
        t0 = time.monotonic()
        try:
            notes = fn()
            print(f"PASS {name} ({time.monotonic() - t0:.2f}s)")
            for n in notes:
                print(f"  - {n}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            import traceback

            print(f"FAIL {name} ({time.monotonic() - t0:.2f}s): {type(exc).__name__}: {exc}")
            traceback.print_exc()
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
