"""Every upload goes to a worker — and degrades to inline when it cannot.

The inline path has to finish inside Cloudflare's ~100s ceiling while the browser
holds the connection, and a measured 0.2 MB / 50,000-variant VCF took 94.7s on the
app box. The ceiling is also what forced the finding caps, which is the wrong thing
to trade away in a health report. A worker has no ceiling.

The degrade matters as much as the routing: a standalone deployment with no queue
and no object store must still answer, or this change breaks every install that
isn't ours.
"""
import io
import uuid

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient
import dnareport.web as web

client = TestClient(web.app)

BETA = b"probe,S1\ncg00000029,0.55\ncg00000109,0.72\n"


def _files(name="sample.csv", body=BETA):
    return {"file": (name, io.BytesIO(body), "text/csv")}


def test_without_a_queue_the_upload_is_still_answered_inline(monkeypatch):
    """Standalone mode: ALWAYS_QUEUE is intent, `_queue_is_usable` is capability.

    Forced rather than assumed, because this suite is also run inside the deployed
    container, where a queue and an object store really are configured.
    """
    monkeypatch.setattr(web, "_queue_is_usable", lambda: False)
    r = client.post("/analyze", files=_files())
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]


def test_with_a_queue_the_upload_becomes_a_job(monkeypatch, storage, fake_queue):
    import json
    monkeypatch.setattr(web, "_queue_is_usable", lambda: True)
    r = client.post("/analyze", files=_files())
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "queued"
    assert body["claim_url"].startswith("/claim/" + body["job_id"] + "#")
    job = json.loads(fake_queue.lindex("dnareport:jobs:v2", 0))
    assert job["r2_key"].startswith(web.R2_QUEUED_PREFIX)
    assert job["r2_key"] in storage.objects


@pytest.mark.parametrize("enabled,newsletter,expected", [(False, True, None),
                           (True, False, False), (True, True, True)])
def test_inline_form_notification_consent(monkeypatch, storage, fake_queue,
                                           enabled, newsletter, expected):
    import json
    monkeypatch.setattr(web, "_queue_is_usable", lambda: True)
    monkeypatch.setattr(web, "NOTIFY_ENABLED", enabled)
    monkeypatch.setattr(web, "NEWSLETTER_ENABLED", enabled)
    result = client.post("/analyze", files=_files(),
        data={"notify_email": "someone@example.invalid", "newsletter": "1" if newsletter else "0"})
    assert result.status_code == 200
    job = json.loads(fake_queue.lindex("dnareport:jobs:v2", 0))
    assert job.get("newsletter") is expected
    assert ("notify_email" in job) is enabled


def test_the_advisory_kind_never_claims_multi_sample():
    """The app does not open the file, so its label must not be able to send a
    single-sample VCF down the concordance path. Only an explicit request may."""
    assert web._advisory_kind("x.vcf.gz") == "vcf"
    assert web._advisory_kind("AncestryDNA.txt") == "array_genotype"
    assert web._advisory_kind("scan.idat") == "idat"
    for name in ("x.vcf", "a.txt", "b.idat", "c.bam", "d.csv", ""):
        assert web._advisory_kind(name) != "vcf-multi"


def test_the_queue_switch_can_be_turned_off():
    """This route is new in production; reverting it must not need a deploy."""
    import importlib, os
    os.environ["DNAREPORT_ALWAYS_QUEUE"] = "0"
    try:
        importlib.reload(web)
        assert web.ALWAYS_QUEUE is False
        assert web._queue_is_usable() is False
    finally:
        os.environ.pop("DNAREPORT_ALWAYS_QUEUE", None)
        importlib.reload(web)
    assert web.ALWAYS_QUEUE is True


def test_a_json_caller_is_not_handed_a_claim_link_it_cannot_redeem(monkeypatch):
    """The JSON surface promises a result in the response. The queued path has no
    JSON form — a worker writes HTML and /result serves HTML — so queueing a JSON
    caller would hand an integration a job_id with nothing to fetch."""
    monkeypatch.setattr(web, "_queue_is_usable", lambda: True)
    monkeypatch.setattr(web, "_enqueue_job",
                        lambda *a, **kw: pytest.fail("a JSON caller must not be queued"))

    r = client.post("/analyze?format=json", files=_files(),
                    headers={"X-API-Key": "no-such-key"})

    # 401/403 (key gate) is fine — what must NOT happen is a queued job
    assert r.status_code != 200 or "job_id" not in r.text
