import gzip
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dnareport import web
from dnareport.detect import InputKind
from dnareport.uploads import UploadError, prepare_upload

VCF = """##fileformat=VCFv4.2
##contig=<ID=1,length=100>
##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">
#CHROM	POS	ID	REF	ALT	QUAL	FILTER	INFO	FORMAT	fixture-a	fixture-b
1	2	.	A	C	50	PASS	.	GT	0/1	0/0
"""


@pytest.mark.parametrize("format", ["plain","gzip","bgzf","zip"])
def test_prepare_upload_counts_samples_after_normalizing(tmp_path, format):
    name = tmp_path / "sample.vcf"
    if format == "plain":
        name.write_text(VCF)
    elif format == "gzip":
        name = name.with_suffix(".vcf.gz")
        name.write_bytes(gzip.compress(VCF.encode()))
    elif format == "bgzf":
        from pysam import BGZFile
        name = name.with_suffix(".vcf.gz")
        with BGZFile(name, "wb") as stream:
            stream.write(VCF.encode())
    else:
        name = name.with_suffix(".zip")
        with zipfile.ZipFile(name, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("sample.vcf", VCF)
    with prepare_upload(str(name), str(tmp_path)) as (prepared, kind, count, _):
        assert Path(prepared).read_text() == VCF
        assert kind == InputKind.VCF and count == 2
    assert not list(tmp_path.glob("prepared-*"))


def test_expansion_cap_cleans_scratch(tmp_path):
    name = tmp_path / "sample.vcf.gz"
    name.write_bytes(gzip.compress(VCF.encode()))
    with pytest.raises(UploadError, match="expanded") as exc:
        with prepare_upload(str(name), str(tmp_path), expanded_limit=100):
            pytest.fail("should not dispatch beyond its configured cap")
    assert exc.value.status == 413 and not list(tmp_path.glob("prepared-*"))


def test_body_limiter_counts_streamed_bytes_before_handler(monkeypatch):
    from fastapi import FastAPI, Request
    from dnareport.http_safety import HttpSafety
    called = False
    app = FastAPI()
    app.add_middleware(HttpSafety, multipart_body_limit=32, json_body_limit=16)

    @app.post("/upload/demo")
    async def handler(request: Request):
        nonlocal called
        await request.body()
        called = True
        return {"status": "received"}

    def chunks():
        yield b"x" * 8
        yield b"x" * 9

    response = TestClient(app).post("/upload/demo", content=chunks())
    assert response.status_code == 413 and not called
    assert response.headers["cache-control"] == "no-store"


def test_worker_compatibility_gate_uses_full_app_revision(monkeypatch, storage, fake_queue):
    revision = "a" * 40
    monkeypatch.setattr(web, "BUILD_COMMIT", revision)
    monkeypatch.setattr(web, "REQUIRE_MATCHED_WORKERS", True)
    client = TestClient(web.app)
    upload = {"filename":"fixture.vcf", "size":10}
    assert client.post("/upload/multipart/create", json=upload).status_code == 503
    fake_queue.set("dnareport:worker:default:fixture", '{"protocol":2,"app_revision":"aaaaaaa"}')
    assert client.get("/health").json()["compatible_worker"] is False
    fake_queue.set("dnareport:worker:default:fixture", '{"protocol":2,"app_revision":"'+revision+'"}')
    assert client.get("/health").json()["compatible_worker"] is True
    assert client.post("/upload/multipart/create", json=upload).status_code == 200


def test_notification_controls_are_hidden_without_delivery_support(monkeypatch):
    monkeypatch.setattr(web, "NOTIFY_ENABLED", False)
    monkeypatch.setattr(web, "NEWSLETTER_ENABLED", False)
    response = TestClient(web.app).get("/")
    assert '<div class="field" hidden>\n       <label for="notify_email">' in response.text
    assert "may query scientific services" in response.text
