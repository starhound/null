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
