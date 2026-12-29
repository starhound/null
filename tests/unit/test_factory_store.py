import pytest

from null.factory import ApiError, FactoryStore


def seeded(store):
    store.create_work_order({"id":"wo", "repo":"/repo", "baseline_sha":"a", "candidate_sha":"b", "test_files":[], "required_checks":[]})
    store.create_run("wo", {"run_id":"r", "role":"candidate"})
    return store.claim("r", {"worker_id":"worker", "lease_seconds":30}), {"candidate_sha":"b", "test_revision":store.get_work_order("wo")["test_revision"]}


def test_expired_claim_fences_old_worker_submit_and_renew(tmp_path):
    now = [100.0]
    store = FactoryStore(tmp_path / "factory.db", clock=lambda: now[0])
    lease, _ = seeded(store)
    now[0] = lease["lease_expires_at"] + 1
    new_lease = store.claim("r", {"worker_id":"new-worker", "lease_seconds":30})
    old_submit = {"worker_id":"worker", "lease_token":lease["lease_token"], "result":{"status":"passed", "evidence_digest":"sha256:"+"1"*64}}
    with pytest.raises(ApiError) as error:
        store.submit("r", old_submit)
    assert (error.value.status, error.value.code) == (409, "lease_lost")
    with pytest.raises(ApiError) as error:
        store.renew("r", {"worker_id":"worker", "lease_token":lease["lease_token"], "lease_seconds":30})
    assert (error.value.status, error.value.code) == (409, "lease_lost")
    assert store.get_run("r")["lease_token"] == new_lease["lease_token"]
    assert store.get_run("r")["status"] == "running"


def test_approval_requires_latest_fresh_evidence_tuple_and_failed_run_is_not_approvable(tmp_path):
    store = FactoryStore(tmp_path / "factory.db", clock=lambda: 100.0)
    lease, tuple_ = seeded(store)
    digest = "sha256:" + "2"*64
    store.submit("r", {"worker_id":"worker", "lease_token":lease["lease_token"], "result":{"status":"passed", "evidence_digest":digest, "checks":[]}})
    approved = store.approve("wo", {**tuple_, "evidence_digest":digest})
    assert approved["work_order"]["approval_state"] == "approved"
    assert store.approve("wo", {**tuple_, "evidence_digest":digest})["approval_id"] == approved["approval_id"]

    store.create_run("wo", {"run_id":"r2", "role":"candidate"})
    next_lease = store.claim("r2", {"worker_id":"worker2", "lease_seconds":30})
    digest2 = "sha256:" + "3"*64
    store.submit("r2", {"worker_id":"worker2", "lease_token":next_lease["lease_token"], "result":{"status":"failed", "evidence_digest":digest2, "checks":[]}})
    fresh = store.get_work_order("wo")
    assert fresh["approval_state"] == "checks_failed"
    with pytest.raises(ApiError) as error:
        store.approve("wo", {**tuple_, "evidence_digest":digest2})
    assert (error.value.status, error.value.reason) == (409, "fresh_evidence_required")
    assert store.get_work_order("wo")["current_approval_id"] is None
