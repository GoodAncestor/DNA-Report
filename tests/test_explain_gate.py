import json

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient

from dnareport import explain
from dnareport.detect import InputKind
import dnareport.web as web


client = TestClient(web.app)


def test_only_admin_key_can_pick_a_cli_backend():
    assert web.explain_backend_for("admin", "codex_cli") == "codex_cli"
    assert web.explain_backend_for("admin", "claude_cli") == "claude_cli"
    assert web.explain_backend_for("admin", "nonsense") is None
    assert web.explain_backend_for("partner", "codex_cli") is None
    assert web.explain_backend_for("", "codex_cli") is None


def test_job_payload_carries_the_approved_backend(fake_queue):
    web._enqueue_job("incoming/x.vcf", "vcf", explain_backend="codex_cli")
    job = json.loads(fake_queue.lindex("dnareport:jobs:v2", 0))
    assert job["explain_backend"] == "codex_cli"


def test_enqueue_passes_an_admin_choice_without_passing_the_key(monkeypatch, fake_queue):
    monkeypatch.setattr(web, "API_KEYS", {"admin-secret":"admin"})
    monkeypatch.setattr(web, "ENQUEUE_TOKEN", "edge-secret")
    response = client.post("/enqueue?explain=codex_cli",
                           json={"r2_key":"incoming/x.vcf","kind":"vcf"},
                           headers={"Authorization":"Bearer edge-secret","X-API-Key":"admin-secret"})
    assert response.status_code == 200, response.text
    raw = fake_queue.lindex("dnareport:jobs:v2", 0)
    assert json.loads(raw)["explain_backend"] == "codex_cli"
    assert b"admin-secret" not in raw


def test_analyze_r2_passes_an_admin_choice_to_its_job(monkeypatch, storage, fake_queue):
    monkeypatch.setattr(web, "API_KEYS", {"admin-secret":"admin"})
    init = client.post("/upload/sign", json={"filename":"x.vcf","size":10}).json()
    storage.put_part(1, b"x" * 10)
    response = client.post("/analyze/r2?explain=claude_cli", json={"session_id":init["session_id"]},
                          headers={"X-API-Key":"admin-secret", "X-Upload-Token":init["upload_token"]})
    assert response.status_code == 200, response.text
    assert json.loads(fake_queue.lindex("dnareport:jobs:v2", 0))["explain_backend"] == "claude_cli"


def test_inline_path_reads_the_cache_only(monkeypatch, tmp_path):
    local = tmp_path / "sample.csv"
    local.write_text("probe,S1\ncg00000029,0.55\n")
    result = type("Result", (), {"findings": [], "notes": [], "scan_stats": {}})()
    calls = []

    monkeypatch.setattr(web, "detect", lambda path: InputKind.BETA_MATRIX)
    monkeypatch.setattr(web, "analyze", lambda path, tissue=None: result)
    monkeypatch.setattr(
        explain,
        "explain_promoted",
        lambda actual, **kwargs: calls.append((actual, kwargs)),
    )
    monkeypatch.setattr(web, "report_html", lambda *args, **kwargs: "<html></html>")

    web._run_and_respond(str(local), "blood", filename="sample.csv")

    assert calls == [(result, {"cache_only": True})]
