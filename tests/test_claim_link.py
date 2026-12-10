import gzip
import json
from urllib.parse import urlsplit

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient
from dnareport import job_state, web


@pytest.fixture
def client():
    return TestClient(web.app, base_url="https://testserver")


def create_job(q):
    receipt = job_state.Receipt.new()
    assert job_state.enqueue(q, "dnareport:jobs:v2", receipt, "{}") == 1
    return receipt


def auth(receipt):
    return {"X-Report-Token": receipt.token}


def test_unknown_id_is_not_pending(client):
    assert client.get("/result/" + "a" * 32).status_code == 404


def test_claim_fragment_redeems_scoped_cookie_and_result_can_be_revoked(client, fake_queue, monkeypatch):
    claim = create_job(fake_queue)
    path = "/result/" + claim.job_id
    assert urlsplit(claim.body()["claim_url"]).fragment == claim.token
    assert client.get(path).status_code == 404
    assert client.get("/claim/" + claim.job_id).headers["cache-control"] == "no-store"
    r = client.post(path + "/session", headers=auth(claim))
    assert r.status_code == 204
    assert all(flag in r.headers["set-cookie"] for flag in ("HttpOnly", "Secure", "SameSite=strict", "Path=" + path))
    r = client.get(path)
    assert r.status_code == 202 and r.headers["retry-after"] == "15"
    assert r.headers["referrer-policy"] == "no-referrer"
    assert "Copy private link" in r.text
    assert client.get(path + "/link").json() == {"claim_url": claim.body()["claim_url"]}
    job_state.transition(fake_queue, claim.job_id, "ready")
    monkeypatch.setattr(web, "_r2_result_html",
                        lambda job, fmt: {"html":"<html><body>report</body></html>",
                                          "json":'{"findings":[]}',"md":"# private report"}[fmt])
    assert client.get(path + "?format=md").headers["content-disposition"].startswith("attachment;")
    assert client.get(path, headers={"Accept":"application/json"}).json() == {"findings":[]}
    assert client.delete(path).status_code == 403
    assert client.delete(path, headers=auth(claim)).status_code == 204
    assert client.get(path, headers=auth(claim)).status_code == 410
    assert job_state.transition(fake_queue, claim.job_id, "ready") == 0


def test_status_and_mcp_agree(client, fake_queue, monkeypatch):
    claim = create_job(fake_queue)
    url = f"/result/{claim.job_id}?format=json"
    mcp_ref = claim.job_id + "." + claim.token
    assert web._read_report_for_mcp(claim.job_id)["status"] == "not_found"
    for phase in ("queued", "running"):
        job_state.transition(fake_queue, claim.job_id, phase)
        response = client.get(url, headers=auth(claim))
        assert response.status_code == 202 and response.json()["status"] == phase
        assert web._read_report_for_mcp(mcp_ref)["status"] == phase
    job_state.transition(fake_queue, claim.job_id, "failed", "unreadable_vcf")
    assert client.get(url, headers=auth(claim)).status_code == 500
    assert "VCF header" in web._read_report_for_mcp(mcp_ref)["detail"]


def test_ready_but_missing_storage_is_unavailable_not_pending(client, fake_queue):
    claim = create_job(fake_queue)
    job_state.transition(fake_queue, claim.job_id, "ready")
    assert client.get("/result/" + claim.job_id, headers=auth(claim)).status_code == 503


def test_state_backend_outage_never_falls_back_to_r2(client, monkeypatch):
    def outage(*a):
        raise ConnectionError("queue unreachable")
    def unexpected(*a):
        pytest.fail("Storage must not be queried without checking authorization.")
    monkeypatch.setattr(web, "_queue", outage)
    monkeypatch.setattr(web, "_r2_result_html", unexpected)
    assert client.get("/result/" + "a" * 32).status_code == 503


def test_legacy_report_works_until_retention_limit(client, fake_queue, monkeypatch):
    import time
    job_id = "b" * 32
    fake_queue.set(f"dnareport:queued:{job_id}", str(time.time() - 60))
    monkeypatch.setattr(web, "_r2_result_html", lambda *args: '# ready')
    assert client.get(f"/result/{job_id}?format=md").status_code == 200
    fake_queue.set(f"dnareport:queued:{job_id}", str(time.time() - job_state.REPORT_TTL - 1))
    assert client.get(f"/result/{job_id}?format=md").status_code == 410


def test_gzip_result_is_bounded(monkeypatch):
    monkeypatch.setattr(web, "MAX_RESULT_BYTES", 100)
    assert web._maybe_gunzip(gzip.compress(b"report")) == b"report"
    with pytest.raises(web.ResultUnavailable):
        web._maybe_gunzip(gzip.compress(b"report" * 20))
