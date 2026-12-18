import pytest

from null.factory import ApiError, FactoryStore


def seeded(store):
    store.create_work_order({"id": "wo", "repo": "/repo", "baseline_sha": "a", "candidate_sha": "b", "test_files": [], "required_checks": []})
    store.create_run("wo", {"run_id": "r", "role": "candidate"})
    lease = store.claim("r", {"worker_id": "worker", "lease_seconds": 30})
    return lease, {"candidate_sha": "b", "test_revision": store.get_work_order("wo")["test_revision"]}


def test_expired_claim_fences_old_worker_submit_and_renew(tmp_path):
    now = [100.0]
    store = FactoryStore(tmp_path / "factory.db", clock=lambda: now[0])
    lease, _ = seeded(store)
    now[0] = lease["lease_expires_at"] + 1
    new_lease = store.claim("r", {"worker_id": "new-worker", "lease_seconds": 30})
    stale = {"worker_id": "worker", "lease_token": lease["lease_token"], "result": {"status": "passed", "evidence_digest": "sha256:" + "1" * 64}}
    with pytest.raises(ApiError) as error:
        store.submit("r", stale)
    assert (error.value.status, error.value.code) == (409, "lease_lost")
    with pytest.raises(ApiError) as error:
        store.renew("r", {"worker_id": "worker", "lease_token": lease["lease_token"], "lease_seconds": 30})
    assert (error.value.status, error.value.code) == (409, "lease_lost")
    assert store.get_run("r")["lease_token"] == new_lease["lease_token"]
    assert store.get_run("r")["status"] == "running"


def test_approval_requires_latest_fresh_evidence_and_passed_run(tmp_path):
    store = FactoryStore(tmp_path / "factory.db", clock=lambda: 100.0)
    lease, tuple_ = seeded(store)
    digest = "sha256:" + "2" * 64
    store.submit("r", {"worker_id": "worker", "lease_token": lease["lease_token"], "result": {"status": "passed", "evidence_digest": digest, "checks": []}})
    approved = store.approve("wo", {**tuple_, "evidence_digest": digest})
    assert approved["work_order"]["approval_state"] == "approved"
    assert store.approve("wo", {**tuple_, "evidence_digest": digest})["approval_id"] == approved["approval_id"]
    store.create_run("wo", {"run_id": "r2", "role": "candidate"})
    lease2 = store.claim("r2", {"worker_id": "worker2", "lease_seconds": 30})
    digest2 = "sha256:" + "3" * 64
    store.submit("r2", {"worker_id": "worker2", "lease_token": lease2["lease_token"], "result": {"status": "failed", "evidence_digest": digest2, "checks": []}})
    assert store.get_work_order("wo")["approval_state"] == "checks_failed"
    with pytest.raises(ApiError) as error:
        store.approve("wo", {**tuple_, "evidence_digest": digest2})
    assert (error.value.status, error.value.reason) == (409, "fresh_evidence_required")


def test_request_changes_is_evidence_bound_and_append_only(tmp_path):
    store = FactoryStore(tmp_path / "factory.db", clock=lambda: 100.0)
    lease, tuple_ = seeded(store)
    digest = "sha256:" + "4" * 64
    store.submit("r", {"worker_id": "worker", "lease_token": lease["lease_token"], "result": {"status": "failed", "evidence_digest": digest, "checks": []}})
    with pytest.raises(ApiError) as error:
        store.request_changes("wo", {**tuple_, "evidence_digest": "sha256:" + "0" * 64, "comment": "fix it"})
    assert (error.value.status, error.value.reason) == (409, "evidence_stale")
    response = store.request_changes("wo", {**tuple_, "evidence_digest": digest, "comment": "  Please fix the failing check.  "})
    assert response["decision"]["comment"] == "Please fix the failing check."
    assert response["work_order"]["approval_state"] == "changes_requested"
    assert response["work_order"]["change_request"]["evidence_digest"] == digest
    with pytest.raises(ApiError):
        store.request_changes("wo", {**tuple_, "evidence_digest": digest, "comment": " "})
    assert len(store.get_work_order("wo")["change_requests"]) == 1


def test_identical_evidence_retry_preserves_active_approval(tmp_path):
    store = FactoryStore(tmp_path / "factory.db", clock=lambda: 100.0)
    lease, request = seeded(store)
    digest = "sha256:" + "5" * 64
    result = {"status": "passed", "evidence_digest": digest, "checks": []}
    store.submit("r", {"worker_id": "worker", "lease_token": lease["lease_token"], "result": result})
    approved = store.approve("wo", {**request, "evidence_digest": digest})
    store.create_run("wo", {"run_id": "retry", "role": "candidate"})
    lease2 = store.claim("retry", {"worker_id": "worker2", "lease_seconds": 30})
    store.submit("retry", {"worker_id": "worker2", "lease_token": lease2["lease_token"], "result": result})
    work_order = store.get_work_order("wo")
    assert work_order["approval_state"] == "approved"
    assert work_order["current_approval_id"] == approved["approval_id"]
    assert work_order["approval_history"][0]["state"] == "active"


def test_failed_latest_run_reports_fresh_evidence_required(tmp_path):
    store = FactoryStore(tmp_path / "factory.db", clock=lambda: 100.0)
    lease, request = seeded(store)
    digest = "sha256:" + "6" * 64
    store.submit("r", {"worker_id": "worker", "lease_token": lease["lease_token"], "result": {"status": "failed", "evidence_digest": digest}})
    with pytest.raises(ApiError) as error:
        store.approve("wo", {**request, "evidence_digest": digest})
    assert (error.value.status, error.value.code, error.value.reason) == (409, "stale", "fresh_evidence_required")


def test_review_views_reflect_latest_check_results_and_baseline(tmp_path):
    store = FactoryStore(tmp_path / "factory.db", clock=lambda: 100.0)
    store.create_work_order({"id": "wo", "repo": "/repo", "baseline_sha": "a", "candidate_sha": "b", "test_files": [], "required_checks": [{"name": "unit", "cwd": ".", "argv": ["true"]}]})
    for run_id, role, sha, status in [("base", "baseline", "a", "failed"), ("cand", "candidate", "b", "passed")]:
        store.create_run("wo", {"run_id": run_id, "role": role})
        lease = store.claim(run_id, {"worker_id": run_id, "lease_seconds": 30})
        store.submit(run_id, {"worker_id": run_id, "lease_token": lease["lease_token"], "result": {"status": status, "evidence_digest": "sha256:" + ("7" if role == "baseline" else "8") * 64, "checks": [{"name": "unit", "status": status}]}})
    view = store.get_work_order("wo")
    assert view["required_checks"] == [{"name": "unit", "status": "passed"}]
    assert view["candidate"]["status"] == "passed"
    assert view["baseline"]["status"] == "failed"


def test_revise_work_order_supersedes_approval_and_resolves_change_request(tmp_path):
    store = FactoryStore(tmp_path / "factory.db", clock=lambda: 100.0)
    lease, request = seeded(store)
    digest = "sha256:" + "9" * 64
    store.submit("r", {"worker_id": "worker", "lease_token": lease["lease_token"], "result": {"status": "passed", "evidence_digest": digest}})
    approval = store.approve("wo", {**request, "evidence_digest": digest})
    store.request_changes("wo", {**request, "evidence_digest": digest, "comment": "please revise"})
    updated = store.revise_work_order("wo", {"candidate_sha": "c"})
    view = updated["work_order"]
    assert updated["reasons"] == ["candidate_changed"]
    assert view["approval_state"] == "none" and view["decision_reason"] == "candidate_changed"
    assert view["evidence_digest"] is None and view["current_approval_id"] is None
    assert view["approval_history"][0]["id"] == approval["approval_id"]
    assert view["approval_history"][0]["supersession_reason"] == "changes_requested"
    assert view["change_requests"][0]["resolved_by_candidate_sha"] == "c"


def test_revise_work_order_supersedes_active_approval_with_trigger_reason(tmp_path):
    store = FactoryStore(tmp_path / "factory.db", clock=lambda: 100.0)
    lease, request = seeded(store)
    digest = "sha256:" + "a" * 64
    store.submit("r", {"worker_id": "worker", "lease_token": lease["lease_token"], "result": {"status": "passed", "evidence_digest": digest}})
    approval = store.approve("wo", {**request, "evidence_digest": digest})
    updated = store.revise_work_order("wo", {"candidate_sha": "c"})
    view = updated["work_order"]
    assert updated["reasons"] == ["candidate_changed"]
    assert updated["superseded"] == [{"approval_id": approval["approval_id"], "reason": "candidate_changed", "reasons": ["candidate_changed"]}]
    assert view["approval_state"] == "stale"
    assert view["approval_history"][0]["supersession_reason"] == "candidate_changed"


def test_review_queue_filters_and_cursor_pages(tmp_path):
    store = FactoryStore(tmp_path / "factory.db", clock=lambda: 100.0)
    for name in ("one", "two", "three"):
        store.create_work_order({"id": name, "repo": "/repo", "baseline_sha": "a", "candidate_sha": "b", "test_files": [], "required_checks": []})
    for idx, name in enumerate(("one", "two")):
        store.create_run(name, {"run_id": "r" + name, "role": "candidate"})
        lease = store.claim("r" + name, {"worker_id": name, "lease_seconds": 30})
        status = "passed" if idx == 0 else "failed"
        store.submit("r" + name, {"worker_id": name, "lease_token": lease["lease_token"], "result": {"status": status, "evidence_digest": f"sha256:{idx}"}})
    page = store.review_queue({"limit": 1})
    assert len(page["items"]) == 1 and page["next_cursor"]
    page2 = store.review_queue({"limit": 1, "cursor": page["next_cursor"]})
    assert len(page2["items"]) == 1
    assert {x["approval_state"] for x in store.review_queue({"approval_state": "checks_failed"})["items"]} == {"checks_failed"}
    assert {x["work_order_id"] for x in store.review_queue()["items"]} == {"one", "two"}


def test_review_diff_is_sha_bound_and_truncated_with_full_digest(tmp_path):
    import subprocess
    repo = tmp_path / "repo"
    repo.mkdir()
    def git(*args):
        return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()
    git("init", "-q")
    git("config", "user.name", "Factory Test")
    git("config", "user.email", "factory@example.invalid")
    (repo / "file.txt").write_text("before\n")
    git("add", "file.txt"); git("commit", "-qm", "base"); base = git("rev-parse", "HEAD")
    (repo / "file.txt").write_text("after\n" * 100)
    git("commit", "-qam", "candidate"); candidate = git("rev-parse", "HEAD")
    store = FactoryStore(tmp_path / "factory.db")
    store.create_work_order({"id": "diff", "repo": str(repo), "baseline_sha": base, "candidate_sha": candidate, "test_files": [], "required_checks": []})
    whole = store.review_diff("diff")
    small = store.review_diff("diff", max_bytes=64)
    assert small["baseline_sha"] == base and small["candidate_sha"] == candidate
    assert small["truncated"] is True and small["bytes_returned"] <= 64
    assert small["bytes_total"] == whole["bytes_total"]
    assert small["diff_sha256"] == whole["diff_sha256"]
    assert small["diff_sha256"].startswith("sha256:")
