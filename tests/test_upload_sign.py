"""The external storage API is verified without sending any network requests."""
import json
import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient
from dnareport import upload_sessions, web

client = TestClient(web.app)


def _open(path="multipart/create", size=10, filename="private-sample.vcf.gz", **kwargs):
    return client.post(f"/upload/{path}", json={"filename": filename, "size": size, **kwargs})


def _post(path, session, **fields):
    return client.post(path, json={"session_id": session["session_id"], **fields},
                       headers={"X-Upload-Token": session["upload_token"]})


def test_sign_binds_exact_content_length_and_uses_opaque_key(storage):
    session = _open("sign").json()
    op, params, expires = storage.calls[0]
    assert op == "upload_part" and params["ContentLength"] == 10 and expires == 900
    assert params["PartNumber"] == 1 and params["Key"].startswith("inline/")
    assert params["Key"].endswith("/sample.vcf.gz")
    assert "private-sample" not in params["Key"]
    assert session["url"].startswith("https://storage.invalid")


def test_botocore_includes_length_in_signature():
    import boto3
    from botocore.config import Config
    from urllib.parse import parse_qs, urlsplit
    s3 = boto3.client("s3", endpoint_url="https://storage.invalid", region_name="auto",
                      aws_access_key_id="test", aws_secret_access_key="test",
                      config=Config(signature_version="s3v4"))
    url = s3.generate_presigned_url("upload_part", Params={"Bucket":"test-bucket",
        "Key":"test","UploadId":"test","PartNumber":1,"ContentLength":10})
    assert parse_qs(urlsplit(url).query)["X-Amz-SignedHeaders"] == ["content-length;host"]


@pytest.mark.parametrize("size", [0, -1, "100", True])
def test_invalid_declared_length_is_rejected(storage, size):
    assert _open(size=size).status_code == 400
    assert not storage.keys


def test_size_and_format_refused_before_object_creation(storage):
    assert _open("sign", size=web.INLINE_R2_MAX + 1).status_code == 413
    assert _open(size=web.MULTIPART_MAX + 1).status_code == 413
    assert _open(filename="genome.bz2").status_code == 415
    assert not storage.keys


def test_direct_finish_requires_session_and_queues_once(storage, fake_queue, monkeypatch):
    monkeypatch.setattr(web, "NOTIFY_ENABLED", True)
    monkeypatch.setattr(web, "NEWSLETTER_ENABLED", True)
    init = _open("sign").json()
    assert client.post("/analyze/r2", json={"session_id": init["session_id"]}).status_code == 404
    assert _post("/analyze/r2", init).status_code == 409
    storage.put_part(1, b"x" * 10)
    r = _post("/analyze/r2", init, notify_email="reader@example.invalid", newsletter=True)
    assert r.status_code == 200, r.text
    job = json.loads(fake_queue.lindex("dnareport:jobs:v2", 0))
    assert job["notify_email"] == "reader@example.invalid" and job["newsletter"] is True
    assert job["notify_claim"] == r.json()["claim_url"]
    storage.objects.clear()                 # worker could have removed the input already
    assert _post("/analyze/r2", init).json() == r.json()
    assert fake_queue.llen("dnareport:jobs:v2") == 1 and storage.completions == 1


def test_multipart_resume_signs_last_length_and_reuses_completed_parts(storage, monkeypatch):
    monkeypatch.setattr(web, "R2_PART_SIZE", 4)
    init = _open().json()
    storage.put_part(1, b"part")
    assert _post("/upload/multipart/status", init).json()["parts"] == [1]
    assert _post("/upload/multipart/sign", init, parts=[2, 3]).status_code == 200
    assert [row[1]["ContentLength"] for row in storage.calls] == [4, 2]
    assert _post("/upload/multipart/sign", init, parts=[4]).status_code == 400
    assert _post("/upload/multipart/sign", init, parts=["2"]).status_code == 400
    storage.put_part(2, b"part")
    storage.put_part(3, b"xx")
    assert _post("/upload/multipart/complete", init).status_code == 200


def test_recover_after_storage_completed_but_queue_was_full(storage, fake_queue, monkeypatch):
    from dnareport import job_state
    monkeypatch.setattr(job_state, "QUEUE_MAX", 1)
    init = _open().json()
    storage.put_part(1, b"x" * 10)
    fake_queue.rpush("dnareport:jobs:v2", "occupied")
    assert _post("/upload/multipart/complete", init).status_code == 503
    assert storage.completions == 1
    assert _post("/upload/multipart/status", init).json()["status"] == "uploaded"
    fake_queue.lpop("dnareport:jobs:v2")
    done = _post("/upload/multipart/complete", init)
    assert done.status_code == 200
    assert storage.completions == 1 and fake_queue.llen("dnareport:jobs:v2") == 1
    assert _post("/upload/multipart/status", init).json() == done.json()


def test_cancel_releases_reservation_and_aborts_storage(storage, fake_queue, monkeypatch):
    monkeypatch.setattr(upload_sessions, "CLIENT_SESSIONS", 1)
    init = _open().json()
    assert _open().status_code == 429
    assert _post("/upload/multipart/cancel", init).status_code == 204
    assert storage.aborts == 1 and fake_queue.zcard(upload_sessions.LEASES) == 0
    assert _post("/upload/multipart/sign", init, parts=[1]).status_code == 404
    assert _open().status_code == 200


def test_queue_keeps_reserved_bytes_until_worker_cleanup(storage, fake_queue, monkeypatch):
    monkeypatch.setattr(upload_sessions, "CLIENT_BYTES", 10)
    init = _open().json()
    storage.put_part(1, b"x" * 10)
    assert _post("/upload/multipart/complete", init).status_code == 200
    assert _open(size=1).status_code == 429
    job = json.loads(fake_queue.lindex("dnareport:jobs:v2", 0))
    assert fake_queue.zrem(upload_sessions.LEASES, job["upload_lease"]) == 1
    assert _open(size=1).status_code == 200


def test_r2_cannot_accept_uploads_without_state_backend(monkeypatch):
    monkeypatch.setattr(web, "_queue", lambda: None)
    assert _open("sign").status_code == 503


@pytest.mark.parametrize("path", ["/upload/sign", "/upload/multipart/create",
                                  "/upload/multipart/sign", "/upload/multipart/complete", "/analyze/r2"])
def test_malformed_json_is_a_client_error(path):
    assert client.post(path, content=b'{"unfinished":', headers={"content-type": "application/json"}).status_code == 400
