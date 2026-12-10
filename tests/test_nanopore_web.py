"""Native upload routing and metadata contracts without real queues or storage."""
import json
import re
import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient

import dnareport.web as web
from dnareport.landing import LANDING_HTML
from dnareport.orchestrate import ReportResult
from dnareport.detect import InputKind

META = {"tissue": "saliva", "age": "42", "sex": "female", "sample_id": "sample-01",
        "reference_build": "hg38", "min_coverage": "12", "combined_strands": True}
BED = "1\t10\t11\tm\t5\t.\t10\t11\t0,0,0\t5\t40\t2\t2\t1\t0\t0\t0\t0\n"


@pytest.fixture
def transport(monkeypatch, storage, fake_queue):
    monkeypatch.setattr(web, "ONT_UPLOADS_ENABLED", True)
    monkeypatch.setattr(web, "_queue_is_usable", lambda: True)
    monkeypatch.setattr(web, "ENQUEUE_TOKEN", "fixture-only-token")
    monkeypatch.setattr(web, "_rate_limit", lambda *args: None)
    return TestClient(web.app), fake_queue, storage


def _start_and_put(client, storage, filename, *, kind=None, direct=False):
    intent = {"filename": filename, "size": 4, **META}
    if kind:
        intent["kind"] = kind
    path = "/upload/sign" if direct else "/upload/multipart/create"
    start = client.post(path, json=intent)
    assert start.status_code == 200, start.text
    storage.put_part(1, b"test")
    ready = start.json()
    return {"session_id": ready["session_id"], **META}, {"X-Upload-Token": ready["upload_token"]}


def assert_meta(job):
    assert job["tissue"] == "saliva"
    assert job["age"] == 42.0
    assert job["sex"] == "female"
    assert job["sample_id"] == "sample-01"
    assert job["reference_build"] == "GRCh38"
    assert job["min_coverage"] == 12
    assert job["combined_strands"] is True


@pytest.mark.parametrize("kind,extension,queue", [
    ("modbam", "bam", "dnareport:jobs:v2:ont"), ("pod5", "pod5", "dnareport:jobs:v2:ont"),
    ("bedmethyl", "bed.gz", "dnareport:jobs:v2")])
def test_multipart_complete_routes_and_preserves_metadata(transport, kind, extension, queue):
    client, jobs, stored = transport
    body, headers = _start_and_put(client, stored, "sample." + extension, kind=kind)
    response = client.post("/upload/multipart/complete", json=body, headers=headers)
    assert response.status_code == 200, response.text
    assert_meta(json.loads(jobs.lindex(queue, 0)))
    assert stored.completions == 1


def test_multipart_metadata_is_checked_before_storage_mutation(transport):
    client, jobs, stored = transport
    for filename, expected in (("calls.bed","reference"), ("sample.pod5","label")):
        response = client.post("/upload/multipart/create", json={"filename":filename,"size":100})
        assert response.status_code == 400 and expected in response.text
    assert not stored.keys and not jobs.llen("dnareport:jobs:v2:ont")


def test_raw_signal_is_an_accepted_upload(transport):
    client, jobs, stored = transport
    response = client.post("/upload/multipart/create", json={"filename":"sample.pod5","size":100,**META})
    assert response.status_code == 200, response.text
    assert stored.keys and not jobs.llen("dnareport:jobs:v2:ont")


def test_direct_storage_route_preserves_metadata_and_routes_ont(transport):
    client, jobs, stored = transport
    body, headers = _start_and_put(client, stored, "sample.modbam", direct=True)
    response = client.post("/analyze/r2", json=body, headers=headers)
    assert response.status_code == 200, response.text
    assert_meta(json.loads(jobs.lindex("dnareport:jobs:v2:ont", 0)))


def test_bedmethyl_post_is_queued_with_metadata(transport):
    client, jobs, _ = transport
    response = client.post("/analyze", files={"file":("calls.bed", BED)},
                           data={**META, "combined_strands":"true"})
    assert response.status_code == 200, response.text
    job = json.loads(jobs.lindex("dnareport:jobs:v2", 0))
    assert job["kind"] == "bedmethyl"
    assert_meta(job)


def test_detected_bedmethyl_requires_build_even_with_table_extension(transport):
    client, jobs, stored = transport
    response = client.post("/analyze", files={"file":("calls.tsv", BED)})
    assert response.status_code == 400
    assert not jobs.llen("dnareport:jobs:v2") and not stored.objects


def test_worker_enqueue_preserves_metadata_and_cannot_misroute_bam(transport):
    client, jobs, _ = transport
    response = client.post("/enqueue", headers={"Authorization":"Bearer fixture-only-token"},
                           json={"r2_key":"incoming/fixture/sample.bam", "kind":"beta_matrix", **META})
    assert response.status_code == 200, response.text
    job = json.loads(jobs.lindex("dnareport:jobs:v2:ont", 0))
    assert job["kind"] == "modbam"
    assert_meta(job)


@pytest.mark.parametrize("invalid", [
    {"sample_id":"../sample"}, {"sample_id":["sample"]}, {"min_coverage":"-1"},
    {"min_coverage":True}, {"min_coverage":1001}, {"combined_strands":"perhaps"},
    {"reference_build":"hg19"}, {"reference_fasta":"/data/reference.fa"},
    {"nanopore_config":{"model":"any"}}, {"tissue":"/data/sample"}, {"kind":[]},
])
def test_invalid_or_server_owned_metadata_never_reaches_queue(transport, invalid):
    client, jobs, _ = transport
    response = client.post("/enqueue", headers={"Authorization":"Bearer fixture-only-token"},
                           json={"r2_key":"incoming/fixture/sample.bam","kind":"modbam",**META,**invalid})
    assert response.status_code == 400, response.text
    assert not jobs.llen("dnareport:jobs:v2:ont")


def test_inline_path_forwards_optional_metadata(monkeypatch, tmp_path):
    calls = []
    path = tmp_path / "sample.csv"
    path.write_text("probe,beta\ncg00000001,0.4\n")
    monkeypatch.setattr(web, "analyze", lambda path, **kw: calls.append(kw) or ReportResult(
        kind=InputKind.BETA_MATRIX, engines=("methylask",)))
    monkeypatch.setattr("dnareport.explain.explain_promoted", lambda *args, **kwargs: None)
    monkeypatch.setattr(web, "report_html", lambda *args, **kwargs: "report")
    web._run_and_respond(str(path), "saliva", **{k: v for k, v in META.items() if k != "tissue"})
    assert_meta(calls[0])


def _js_functions(*names):
    js = "\n".join(re.findall(r"<script>(.*?)</script>", LANDING_HTML, re.S))
    parts = []
    for name in names:
        match = re.search(rf"(?:async )?function {name}\(.*?\n \}}", js, re.S)
        assert match, name
        parts.append(match.group(0))
    return "\n".join(parts)


@pytest.mark.skipif(shutil.which("node") is None, reason="node unavailable")
def test_browser_multipart_sends_every_metadata_field():
    js = _js_functions("uploadMetadata", "notificationFields", "largeUpload")
    program = """
const elements={sample_id:{value:'sample-01'},reference_build:{value:'GRCh38'},
 min_coverage:{value:'12'},combined_strands:{checked:true},notify_email:{value:'reader@example.invalid'},
 newsletter:{checked:true}};
const document={getElementById:key=>elements[key]};
const tissue={value:'saliva'},ageIn={value:'42'},sexIn={value:'female'},ontControls={hidden:false};
const heavyKind=()=> 'bedmethyl',setOverlay=()=>{},fileSlot=async()=> 'slot',savedGet=()=>null,savedSet=()=>{};
const NOTIFY_ENABLED=true,NEWSLETTER_ENABLED=true,cancelUpload=null;
let currentSave;
const sent=[];
async function fetch(){return {ok:true};}
async function storagePost(path,body){
 sent.push([path,body]);
 return path==='create'?{session_id:'fixture',part_size:16}:
  path==='sign'?{urls:{'1':'part-url'}}:{claim_url:'/claim/id#secret'};
}
""" + js + "\nlargeUpload({name:'calls.bed',size:3,slice:()=> new Blob(['part'])}).then(()=>console.log(JSON.stringify(sent)));"
    result = subprocess.run(["node", "-e", program], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    bodies = dict(json.loads(result.stdout))
    for route in ("create", "complete"):
        body = bodies[route]
        assert body["sample_id"] == "sample-01"
        assert body["tissue"] == "saliva" and body["age"] == "42" and body["sex"] == "female"
        assert body["reference_build"] == "GRCh38"
        assert body["min_coverage"] == "12" and body["combined_strands"] is True
    assert bodies["complete"]["newsletter"] is True
    assert bodies["complete"]["notify_email"] == "reader@example.invalid"


@pytest.mark.skipif(shutil.which("node") is None, reason="node unavailable")
def test_browser_inline_formdata_uses_shared_metadata():
    page_js = "\n".join(re.findall(r"<script>(.*?)</script>", LANDING_HTML, re.S))
    form_code = re.search(r"const fd=new FormData\(\);.*?(?=\s*// Opt-ins)", page_js, re.S)
    assert form_code
    program = """
const elements={sample_id:{value:'sample-01'},reference_build:{value:'GRCh38'},
 min_coverage:{value:'12'},combined_strands:{checked:false}};
const document={getElementById:key=>elements[key]};
const tissue={value:'saliva'},ageIn={value:'42'},sexIn={value:'female'},ontControls={hidden:false};
const payload=new Blob(['synthetic']);
""" + _js_functions("uploadMetadata") + "\n" + form_code.group(0) + """
console.log(JSON.stringify(Object.fromEntries([...fd.entries()].filter(([key])=>key!=='file'))));
"""
    result = subprocess.run(["node", "-e", program], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "sample_id": "sample-01", "reference_build": "GRCh38", "min_coverage": "12",
        "combined_strands": "false", "tissue": "saliva", "age": "42", "sex": "female"}


@pytest.mark.skipif(shutil.which("node") is None, reason="node unavailable")
def test_browser_recognizes_real_modkit_rows_and_rejects_truncated_rows():
    cases = [{"name": "calls.bed", "text": BED},
             {"name": "calls.bed", "text": BED.replace("\t", " ")},
             {"name": "calls.bed", "text": "\t".join(BED.split("\t")[:11])},
             {"name": "sample.pod5", "text": ""}]
    page_js = "\n".join(re.findall(r"<script>(.*?)</script>", LANDING_HTML, re.S))
    constants = "\n".join(re.search(rf"const {name}\s*=.*?;", page_js).group(0)
                            for name in ("ALLOWED_EXT", "SNIFF_BINARY", "SNIFF_VCF"))
    js = constants + "\n" + _js_functions("extAllowed", "classifyHead")
    js += "\nconsole.log(JSON.stringify(" + json.dumps(cases) + ".map(c=>({allowed:extAllowed(c.name),label:classifyHead(c.name,c.text)}))));"
    result = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    results = json.loads(result.stdout)
    assert [r["label"] is not None for r in results] == [True, True, False, True]
    assert all(r["allowed"] for r in results)


@pytest.mark.skipif(shutil.which("node") is None, reason="node unavailable")
def test_large_gzip_sniff_reads_bounded_decoded_prefix():
    program = "const SNIFF_BYTES=262144;\n" + _js_functions("sniffHead") + """
const zlib=require('node:zlib'),crypto=require('node:crypto');
const prefix=Buffer.from('synthetic bedMethyl prefix\\n');
const compressed=zlib.gzipSync(Buffer.concat([prefix,crypto.randomBytes(1024*1024)]));
const file=new Blob([compressed]);file.name='calls.bed.gz';
sniffHead(file).then(text=>console.log(JSON.stringify({starts:text.startsWith(prefix.toString()),
 bounded:text.length<=SNIFF_BYTES,compressedSize:compressed.length})));
"""
    result = subprocess.run(["node", "-e", program], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    output = json.loads(result.stdout)
    assert output["starts"] and output["bounded"]
    assert output["compressedSize"] > 262144


@pytest.mark.parametrize('extension', ['bam', 'modbam', 'pod5'])
def test_raw_upload_disabled_before_storage_or_queue(transport, monkeypatch, extension):
    client, jobs, stored = transport
    monkeypatch.setattr(web, 'ONT_UPLOADS_ENABLED', False)
    payload = {'filename': 'sample.' + extension, 'size': 100, **META}
    for route in ("/upload/sign", "/upload/multipart/create"):
        response = client.post(route, json=payload)
        assert response.status_code == 503, (route, response.text)
        assert "/demo/nanopore" in response.text
    response = client.post('/analyze', files={'file': ('sample.' + extension, b'fixture')}, data=META)
    assert response.status_code == 503
    assert not jobs.llen("dnareport:jobs:v2:ont") and not stored.keys
    assert client.get('/health').json()['native_uploads_enabled'] is False
    assert 'const ONT_UPLOADS_ENABLED=false;' in client.get('/').text
