# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 GoodAncestor
"""DNA-Report web front door — the HTTP layer reviewers actually hit.

The CLI (dnareport.cli) is for local/operator use; this is the service Cloudflare
fronts. It is deliberately thin: it owns routing decisions (inline vs queued) and
result serving, and delegates all analysis to the orchestrator + engines.

Endpoints:
  GET  /                        -> the upload page (dnareport.landing).
  POST /analyze                 -> small INLINE upload (23andMe, small beta-matrix,
                                   single VCF): detect -> run -> render -> return HTML.
                                   Heavy kinds are refused here with a pointer to the
                                   R2 upload flow (they must not stream through the
                                   front door; see dna-report-deploy/cloudflare).
                                   Errors carry a structured body; a browser gets a
                                   rendered refusal page unless it sends
                                   X-Error-Format: json (the upload page does, so it
                                   can show the reason in place).
  POST /upload/sign             -> {filename, size} -> a presigned PUT URL so the
                                   browser sends the file STRAIGHT to R2. Exists
                                   because the edge inspects request bodies and
                                   refuses anything it cannot parse — which is
                                   every zip and every .gz, i.e. most real
                                   uploads. The key is minted here, never taken
                                   from the caller.
  POST /analyze/r2              -> {key} -> pull that object, detect, run, render,
                                   return the report, delete the object. The
                                   INSTANT path for compressed files: same
                                   pipeline as /analyze, different source of
                                   bytes, and deliberately no queue — a consumer
                                   export interprets in seconds and does not need
                                   a claim link.
  GET  /result/{job_id}         -> serve a finished report (202 + waiting page while
                                   the worker is still running it).
  GET  /disclaimer              -> the single canonical product disclaimer.
  GET  /demo/{blood,buccal}     -> bundled real sample reports.
  GET  /demo/combined           -> methylome + genome merged into one report.
  GET  /health                  -> liveness + what this instance can do.
  POST /enqueue                 -> called by the R2 upload Worker after a big file
                                   lands in R2: {r2_key, kind, n_samples?} -> push a
                                   job on the queue -> return {job_id}. Bearer-token
                                   auth (ENQUEUE_TOKEN), not reviewer-facing.
  GET  /api/openapi.json,
  GET  /api/docs                -> schema + Swagger for the JSON API. Key-gated, and
                                   disabled entirely when no DNAREPORT_API_KEY is set.

Uploaded files live in a per-request scratch dir that is removed before the
response is returned — the reports promise deletion, so nothing may outlive the
request.

Queue + result store are configured by env (the deployment sets them); with no
queue backend the /enqueue path is disabled and only inline analysis runs, so the
app degrades to a standalone analyzer.
"""
from __future__ import annotations
import os, re, sys, json, uuid, shutil, tempfile, contextlib, math, logging, hmac, html as _html
import base64, subprocess, signal
from pathlib import Path

from fastapi import FastAPI, UploadFile, File, HTTPException, Header, Form, Request
from fastapi.responses import (HTMLResponse, JSONResponse, PlainTextResponse,
                               Response)
from fastapi.concurrency import run_in_threadpool

from . import __version__, job_state, upload_sessions
from .detect import detect, InputKind
from .tiering import job_tier, queue_enabled, QUEUED
from .orchestrate import analyze, compare, _marker_url, _scan_stats
from .report import (KIND_LABEL as _KIND_LABEL, render_report, report_html,
                     compose_result_views, content_type as report_content_type)
from .tissue import infer_tissue
from .landing import LANDING_HTML
from . import pages
from .uploads import (UploadError, ACCEPTED_FORMATS, INLINE_R2_MAX, MAX_UPLOAD_BYTES,
                      MIN_COVERAGE, MAX_COVERAGE, prepare_upload, stream_to_disk)
from .http_safety import HttpSafety

RESULT_DIR = os.environ.get("DNAREPORT_RESULT_DIR", tempfile.gettempdir())
QUEUE_URL = os.environ.get("DNAREPORT_QUEUE_URL")
ENQUEUE_TOKEN = os.environ.get("ENQUEUE_TOKEN")
# Build identity, stamped into the image by the build-image workflow. __version__
# is the package version and moves maybe twice a year, so it cannot tell a fresh
# container from one still serving the previous image — after a deploy, only the
# commit distinguishes them. Unset outside a built image (local dev, tests).
BUILD_COMMIT = os.environ.get("DNAREPORT_COMMIT") or "unknown"
BUILD_TIME = os.environ.get("DNAREPORT_BUILD_TIME") or "unknown"
REQUIRE_MATCHED_WORKERS = os.getenv("DNAREPORT_REQUIRE_MATCHED_WORKERS", "0") == "1"
INLINE_DEADLINE = int(os.getenv("DNAREPORT_INLINE_DEADLINE_S", "75" if BUILD_COMMIT != "unknown" else "0"))
# R2 results bucket: worker-produced reports land here (a worker runs on a
# different machine than the app, so R2 is the shared substrate). The app reads
# from it to serve /result. Only the trusted app holds these read creds — worker
# NODES need only write access. No-op fallback to local disk when R2 is unset
# (the inline /analyze path writes to RESULT_DIR on the same box).
R2_RESULTS_BUCKET = os.environ.get("R2_RESULTS_BUCKET", "dna-report-results")
R2_ENDPOINT = os.environ.get("R2_ENDPOINT")
R2_INCOMING_BUCKET = os.environ.get("R2_BUCKET", "dna-report-incoming")


# Objects for this path land under their own prefix, kept separate from the
# queue's `incoming/`: different lifetimes (deleted the moment analysis returns
# rather than when a worker pulls them), and it keeps /analyze/r2 unable to name
# an object belonging to the queued flow.
R2_INLINE_PREFIX = "inline/"

# Queued uploads keep the `incoming/` prefix the Cloudflare Worker has always
# used: the alien workers pull by r2_key and the lifecycle rule already targets
# it, so changing it would strand both for no gain.
R2_QUEUED_PREFIX = "incoming/"

# Send EVERY upload to a worker instead of analysing it on this box.
#
# The inline path has to finish inside Cloudflare's ~100s ceiling while the
# browser holds the connection, and measurement says it cannot be relied on to:
# a 0.2 MB VCF of 50,000 variants took 94.7s on this box, and two concurrent
# genomes would push both past the edge. Worse, the ceiling is what forced the
# caps — the GWAS cut to 1,000 of 442,712 associations exists because a complete
# report could not be built in time, which for a health report is the wrong thing
# to trade away.
#
# A worker has no such ceiling, so queueing lets the analysis be complete. Speed
# becomes an outcome rather than a routing decision: a consumer export that
# interprets in five seconds still shows a report in five seconds, because the
# claim link resolves the moment the worker writes it.
#
# The inline code is deliberately LEFT IN PLACE behind this switch. Set
# DNAREPORT_ALWAYS_QUEUE=0 to put every upload back on the old path — the queued
# route is new in production and this is how it gets reverted without a deploy.
ALWAYS_QUEUE = os.environ.get("DNAREPORT_ALWAYS_QUEUE", "1") not in ("0", "", "false")
NOTIFY_ENABLED = os.getenv("DNAREPORT_NOTIFY_ENABLED", "0") == "1"
NEWSLETTER_ENABLED = NOTIFY_ENABLED and os.getenv("DNAREPORT_NEWSLETTER_ENABLED", "0") == "1"
ONT_UPLOADS_ENABLED = os.environ.get("DNAREPORT_ONT_UPLOADS_ENABLED", "0").lower() in ("1", "true")


def _require_native_worker(kind):
    if isinstance(kind, str) and kind in {"modbam", "pod5"} and not ONT_UPLOADS_ENABLED:
        raise UploadError(
            "nanopore_worker_unavailable", "Raw Nanopore uploads are not enabled yet",
            "This site is awaiting a configured sequencing worker. No sequencing job was queued.",
            hint="Open /demo/nanopore to try the synthetic report. Prepared bedMethyl and VCF files can use the ordinary upload.",
            status=503)

# R2 requires >= 5 MB for every part except the last. 16 MB matches what the
# Worker-proxied flow used, so a browser's memory profile per part is unchanged.
R2_PART_SIZE = 16 * 1024 * 1024

# Ceiling for a queued upload. Matches the Cloudflare Worker's own MAX_BYTES so
# the two paths cannot disagree about what is acceptable — the Worker route still
# exists and still enforces its own.
MULTIPART_MAX = int(os.environ.get("DNAREPORT_MULTIPART_MAX", 4 * 1024**3))

# Kinds a queued job may declare. Mirrors KINDS in the Worker and the worker's own
# dispatch; the analysis re-detects from the file regardless, so this is a gate on
# what may be enqueued rather than a statement about what the file is.
_QUEUE_KINDS = {"vcf", "vcf-multi", "idat", "modbam", "pod5", "bedmethyl", "beta_matrix",
                "23andme", "array_genotype"}


async def _json_body(request) -> dict:
    """Parse a JSON request body, answering 400 rather than 500 when it is not
    JSON. A malformed body is the caller's mistake and should read as one — a
    500 sends whoever is debugging it looking at our logs for a fault that is not
    there, which is exactly what happened while testing this flow."""
    try:
        body = await request.json()
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=400, detail="request body is not valid JSON")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="request body must be an object")
    return body


def _require_own_key(key: str) -> None:
    """A caller may only name an object under the prefix this service mints.

    Without this, `key` is an arbitrary string handed to complete/sign/delete
    against a bucket that also holds other people's uploads.
    """
    if not key.startswith(R2_QUEUED_PREFIX) or ".." in key:
        raise HTTPException(status_code=400, detail="unknown object")


def _r2_client():
    """S3 client configured for R2.

    region_name='auto' and s3v4 are both required: without them a presigned URL
    is minted happily and then rejected with 401 at PUT time, which reads as a
    credentials problem and is not one. Measured 2026-08-03.
    """
    import boto3
    from botocore.config import Config
    return boto3.client("s3", endpoint_url=R2_ENDPOINT, region_name="auto",
                        config=Config(signature_version="s3v4", connect_timeout=4, read_timeout=10,
                                      retries={"total_max_attempts": 2}))

class ResultUnavailable(Exception):
    """Storage could not be checked. Distinct from an absent key."""


MAX_RESULT_BYTES = int(os.getenv("DNAREPORT_MAX_RESULT_BYTES", 256 * 1024**2))


def _maybe_gunzip(raw: bytes) -> bytes:
    if raw[:2] == b"\x1f\x8b":
        from gzip import GzipFile
        from io import BytesIO
        with GzipFile(fileobj=BytesIO(raw)) as f:
            raw = f.read(MAX_RESULT_BYTES + 1)
    if len(raw) > MAX_RESULT_BYTES:
        raise ResultUnavailable("Stored report is too large to serve.")
    return raw


def _object_missing(exc):
    return str(getattr(exc, "response", {}).get("Error", {}).get("Code", "")) in {
        "NoSuchKey", "404", "NotFound", "NoSuchUpload",
    }


def _r2_result_html(job_id: str, fmt: str = "html") -> str | None:
    if not R2_ENDPOINT:
        return None
    try:
        obj = _r2_client().get_object(Bucket=R2_RESULTS_BUCKET, Key=f"{job_id}.{fmt}")
        with contextlib.closing(obj["Body"]) as stream:
            raw = stream.read(MAX_RESULT_BYTES + 1)
        if len(raw) > MAX_RESULT_BYTES:
            raise ResultUnavailable("Stored report is too large to serve.")
        return _maybe_gunzip(raw).decode("utf-8")
    except Exception as exc:
        if _object_missing(exc):
            return None
        logging.getLogger(__name__).warning("Result storage read failed (%s)", type(exc).__name__)
        raise ResultUnavailable from exc


# API keys for the JSON surface. Must be set explicitly via the DNAREPORT_API_KEY
# env var — there is deliberately NO default, so a public clone ships no working
# key and the JSON API stays closed until an operator sets one. Interactive HTML
# needs no key.
#
# The var holds either a single opaque secret (the original form, still accepted)
# or a comma-separated list of `label:secret` pairs. Labels exist so that usage
# and rate limits are attributable to a consumer and one can be revoked without
# re-issuing everyone else's — enough tenancy for a handful of partners, with no
# database and no dashboard to run. Past that many, this wants a real key store.
_LABEL_RE = re.compile(r"^([A-Za-z0-9_.-]{1,32}):(.+)$", re.S)


def _parse_api_keys(raw: str) -> dict:
    """Map secret -> label. A part is only read as labelled when it matches the
    conservative label pattern; a bare secret that happens to contain a colon
    (generated secrets often do) stays one secret rather than being silently
    split into a label and a shorter one."""
    keys = {}
    for part in (raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        m = _LABEL_RE.match(part)
        if m:
            keys[m.group(2).strip()] = m.group(1)
        else:
            keys[part] = "default"
    return keys


API_KEYS = _parse_api_keys(os.environ.get("DNAREPORT_API_KEY", ""))
# Kept so `/health` and anything else asking "is the JSON API on?" reads the same
# as it did before labels existed.
API_KEY = os.environ.get("DNAREPORT_API_KEY")


def _resolve_key(secret: str):
    """The label this secret belongs to, or None if it is not a key we issued."""
    return API_KEYS.get(secret) if secret else None
_DEMO_DIR = Path(__file__).parent / "demo_data"
_DEMOS = {
    "blood":  ("demo_blood_wholeblood.csv", "blood",
               "Whole-blood methylation profile from a healthy adult (public GEO "
               "sample, chronological age 62). All clocks are valid for blood."),
    "genome": ("demo_genome_conflicting.vcf", "",
               "Whole-genome variant calls carrying ClinVar entries the submitters "
               "disagree about. These are the variants a catalogue cannot settle, "
               "so this is the profile where the AlphaGenome regulatory prediction "
               "and the Predictions filter appear."),
    "buccal": ("demo_buccal_pediatric.csv", "buccal",
               "Buccal (cheek-swab) profile from a children's research cohort. "
               "Shown to demonstrate tissue-mismatch flagging: blood-trained clocks "
               "are marked not-valid rather than shown as misleading numbers."),
}

# OpenAPI schema is generated, but /docs and /openapi.json are served behind the
# API key (see the gated routes below) rather than public — the JSON API is
# key-guarded, so its documentation is too.
def _read_report_for_mcp(report_id: str) -> dict:
    job_id, _, token = report_id.partition(".")
    status, body = _private_report(job_id, token, "json")
    if status == "ready":
        try:
            return {"status": status, "report": json.loads(body)}
        except ValueError:
            return {"status": "unavailable", "detail": "The stored report could not be read."}
    return {"status": status, **body}


@contextlib.asynccontextmanager
async def _lifespan(_app):
    """The MCP session manager MUST be entered by the HOST app.

    A mounted sub-app's own lifespan never runs, so without this every request to
    /mcp fails with "Task group is not initialized". Nothing else in this app
    needs a lifespan, which is exactly why this one is easy to leave out and hard
    to diagnose afterwards.
    """
    if _MCP is None:
        yield
        return
    async with _MCP.session_manager.run():
        yield


_MCP = None
try:
    from .mcp_server import build_mcp, mcp_app
    _MCP = build_mcp(_read_report_for_mcp)
except Exception as _mcp_exc:      # the app must serve reports without MCP
    print(f"MCP server not enabled: {type(_mcp_exc).__name__}: {_mcp_exc}",
          file=sys.stderr, flush=True)

app = FastAPI(title="DNA-Report", docs_url=None, redoc_url=None, openapi_url=None,
              lifespan=_lifespan)
app.add_middleware(HttpSafety, multipart_body_limit=MAX_UPLOAD_BYTES + 1024 * 1024)
if _MCP is not None:
    # Mounted, not proxied: the SDK owns the protocol envelope (per-request _meta,
    # resultType, the Mcp-Method/Mcp-Name header rules), and reimplementing any of
    # that here would be a second, worse implementation of a spec that changes.
    app.mount("/mcp", mcp_app(_MCP))

# Human-facing names for the detected kinds, so a refusal or an empty result can
# say "AncestryDNA-style genotype export" instead of "array_genotype".
def _article(kind) -> str:
    """"A" or "An" for a kind label, so the title and the message body agree."""
    return "An" if _KIND_LABEL.get(kind, "")[:1].upper() in "AEIOU" else "A"


@app.exception_handler(UploadError)
async def _upload_error(request: Request, exc: UploadError):
    """One place decides how a rejected upload is presented.

    A browser gets the rendered refusal page; an API caller gets the structured
    JSON body. Either way the STATUS CODE is a real 4xx — the previous behaviour
    of answering "I could not use this" with HTTP 200 is what made a failed
    upload look identical to nothing happening.
    """
    # The page's own fetch asks for errors as JSON explicitly, because it needs
    # the structured body to render its in-page failure panel — it cannot use
    # this HTML page, and it must keep asking for text/html so a SUCCESSFUL
    # response is still the rendered report rather than the key-gated JSON API.
    # Without this signal the app served itself a refusal page it then discarded,
    # showing "The server answered with HTTP 415" instead of the reason.
    _count(f"status:{exc.status}")
    _count(f"refusal:{exc.code}")
    if request.headers.get("x-error-format", "").lower() == "json":
        return JSONResponse(exc.body(), status_code=exc.status)
    accept = request.headers.get("accept", "")
    wants_html = "text/html" in accept and "application/json" not in accept
    if wants_html:
        return HTMLResponse(
            pages.refusal_page(code=exc.code, title=exc.title, message=exc.message,
                               hint=exc.hint, filename=getattr(exc, "filename", ""),
                               accepted=ACCEPTED_FORMATS if exc.accepted else None),
            status_code=exc.status)
    return JSONResponse(exc.body(), status_code=exc.status)

# ---- lightweight per-key rate limiter (in-memory token bucket) --------------
# The app is a single instance behind the tunnel, so an in-process limiter is
# sufficient; a Redis-backed limiter is the productization step (PRODUCTION_TODO).
import time as _time
import threading as _threading
from collections import OrderedDict
_RATE_MAX = int(os.environ.get("DNAREPORT_RATE_MAX", "60"))        # tokens
_RATE_WINDOW = float(os.environ.get("DNAREPORT_RATE_WINDOW", "60"))  # seconds
_rate_state: OrderedDict[str, list] = OrderedDict()
_rate_lock = _threading.Lock()   # key -> [tokens, last_refill_ts]


def _rate_limit(key: str):
    """Token-bucket: DNAREPORT_RATE_MAX requests per DNAREPORT_RATE_WINDOW per key.
    Raises 429 when exhausted."""
    now = _time.monotonic()
    with _rate_lock:
        tokens, last = _rate_state.pop(key, [_RATE_MAX, now])
        tokens = min(_RATE_MAX, tokens + (now - last) * (_RATE_MAX / _RATE_WINDOW))
        _rate_state[key] = [max(0, tokens - 1), now] if tokens >= 1 else [tokens, now]
        if len(_rate_state) > 100_000:
            _rate_state.popitem(last=False)
    if tokens < 1:
        _count("status:429")
        raise HTTPException(status_code=429, detail="Rate limit exceeded. Try again shortly.")


# ---- concurrency guard on analysis -----------------------------------------
# A rate limit counts requests per minute; it cannot stop N whole-genome analyses
# from arriving in the same second. This box has modest CPU capacity. Each
# inline analysis also occupies one of uvicorn's threadpool slots for its whole
# runtime, so without a cap enough simultaneous uploads stop the process
# answering anything at all — including /health, which is what makes an overload
# look like an outage. Shedding is an explicit 503 + Retry-After so a caller can
# back off, rather than a connection that hangs until the edge times it out.
class _Inflight:
    def __init__(self, limit: int):
        self.limit = limit
        self.count = 0
        self._lock = _threading.Lock()

    def reset(self):
        with self._lock:
            self.count = 0
            self.limit = int(os.environ.get("DNAREPORT_MAX_CONCURRENT", "4"))

    def __enter__(self):
        with self._lock:
            if self.count >= self.limit:
                _count("shed:busy")
                raise HTTPException(
                    status_code=503,
                    detail="The analyser is busy — too many reports are running "
                           "right now. Try again in a moment.",
                    headers={"Retry-After": "30"})
            self.count += 1
        return self

    def __exit__(self, *exc):
        with self._lock:
            self.count = max(0, self.count - 1)
        return False


_inflight = _Inflight(int(os.environ.get("DNAREPORT_MAX_CONCURRENT", "4")))


# ---- counters ---------------------------------------------------------------
# Deliberately not a metrics library: a flat counter map, readable as JSON, is
# enough to answer "is someone hammering us" and costs nothing to scrape.
#
# SCOPE MATTERS. The container runs more than one uvicorn worker, so process-local
# counters would give a scraper a different answer depending on which worker
# answered, and a threshold alert on numbers that bounce is an alert that cries
# wolf. When a queue backend is configured the counters live in Redis and are
# therefore shared and durable across restarts; without one they fall back to
# this dict and /metrics says so, so nobody builds a trigger on the wrong thing.
_counters: dict[str, int] = {}
_counters_lock = _threading.Lock()
_METRICS_HASH = "dnareport:metrics"
_STARTED = _time.time()
_metrics_redis = None      # memoised; see _metrics_client


def _metrics_client():
    """One Redis client for the life of the process.

    _queue() builds a fresh client — and therefore a fresh connection pool and
    socket — on every call. That is fine for enqueueing, which happens once per
    large upload, and wrong here, where a counter is touched on nearly every
    request: it would put a TCP setup and teardown in the hot path of the thing
    it is supposed to be cheaply observing. Returns None when no backend is
    configured, and caches that too so a standalone instance does not retry.
    """
    global _metrics_redis
    if _metrics_redis is None:
        try:
            _metrics_redis = _queue() or False
        except Exception:
            _metrics_redis = False
    return _metrics_redis or None


def _count(name: str, n: int = 1):
    """Increment a counter. Never raises: a metrics failure must not become a
    request failure — losing a count is acceptable, losing a report is not."""
    q = _metrics_client()
    if q is not None:
        try:
            q.hincrby(_METRICS_HASH, name, n)
            return
        except Exception:
            pass       # fall through to the process-local map
    with _counters_lock:
        _counters[name] = _counters.get(name, 0) + n


def _read_counters():
    """(counters, scope). 'shared' means Redis-backed and comparable across
    workers; 'process' means this worker's view only."""
    try:
        q = _metrics_client()
        if q is not None:
            raw = q.hgetall(_METRICS_HASH)
            if raw is not None:
                return ({k.decode() if isinstance(k, bytes) else k:
                         int(v) for k, v in raw.items()}, "shared")
    except Exception:
        pass
    with _counters_lock:
        return (dict(_counters), "process")


def _queue():
    """Lazy redis handle; None when no backend configured (standalone mode)."""
    if not QUEUE_URL:
        return None
    import redis
    return redis.from_url(QUEUE_URL, socket_connect_timeout=2, socket_timeout=3)


def _render_full(result, out_path: str) -> str:
    """Compose the browser report. The composition itself lives in `report.py`
    so the batch worker writes the SAME document — it used to render bio-core's
    findings alone, dropping the notes, glossary and highlights sections from
    every queued report."""
    return render_report(result, out_path)


def _client_key(request) -> str:
    """Rate-limit bucket for an unauthenticated caller.

    Behind Cloudflare every request arrives from an edge address, so
    request.client.host would put the whole internet in one bucket and let a
    single caller exhaust everyone's allowance. CF-Connecting-IP is the real
    client and is set by the edge, which is also why it is only trustworthy
    while the app is only reachable through it.
    """
    return (request.headers.get("cf-connecting-ip")
            or getattr(getattr(request, "client", None), "host", "")
            or "anon")


# Extensions with a parser behind them. The landing page applies the same list
# before uploading so nobody spends hours sending a file we would refuse; this is
# the server-side half, because a client-side gate is a courtesy and not a
# control. Compression suffixes are stripped first — a .vcf.gz is a .vcf.
_SUPPORTED_EXT = {"txt", "csv", "tsv", "vcf", "bed", "bedmethyl", "idat",
                  "bam", "modbam", "pod5", "zip"}


def _extension_supported(filename: str) -> bool:
    name = str(filename).lower()
    if name.endswith(".gz"):
        name = name[:-3]
    ext = name.rsplit(".", 1)[-1] if "." in name else ""
    return ext in _SUPPORTED_EXT


def _check_api_key(x_api_key: str) -> str:
    """Guard the JSON surface and return the caller's label. Fail closed: if no
    key is configured on the server the JSON API is disabled entirely (503),
    never open. Otherwise the caller's key must be one we issued."""
    if not API_KEYS:
        raise HTTPException(status_code=503,
                            detail="JSON API is not enabled on this instance "
                                   "(no DNAREPORT_API_KEY configured).")
    label = _resolve_key(x_api_key)
    if label is None:
        _count("status:401")
        raise HTTPException(status_code=401,
                            detail="JSON output requires a valid API key "
                                   "(header X-API-Key).")
    # Bucket on the LABEL, not the secret, so one tenant burning its allowance
    # cannot spend another's — a shared bucket would make any consumer a denial
    # of service on every other consumer.
    _rate_limit(f"key:{label}")
    _count(f"key:{label}")
    return label


_ADMIN_EXPLAIN = {"codex_cli", "claude_cli"}


def explain_backend_for(key_label: str, requested: str) -> str | None:
    """Return an allowed CLI backend for an administrator-labelled key."""
    if key_label == "admin" and requested in _ADMIN_EXPLAIN:
        return requested
    return None


def _requested_explain_backend(
    requested: str, x_api_key: str = ""
) -> str | None:
    """Authenticate a CLI request without putting its API key on the job."""
    if requested not in _ADMIN_EXPLAIN:
        return None
    label = _check_api_key(x_api_key)
    return explain_backend_for(label, requested)


_BAD_AGE = "Age was not a number between 0 and 120 and was ignored"
_BAD_SEX = "Sex was not female, male, or other and was ignored"


def _person_inputs(age=None, sex=None):
    notes = []
    parsed_age = None
    if age not in (None, ""):
        try:
            candidate = float(age)
        except (TypeError, ValueError):
            candidate = None
        if candidate is None or not math.isfinite(candidate) or not 0 <= candidate <= 120:
            notes.append(_BAD_AGE)
        else:
            parsed_age = candidate

    parsed_sex = str(sex or "").strip().lower() or None
    if parsed_sex not in (None, "female", "male", "other"):
        notes.append(_BAD_SEX)
        parsed_sex = None
    return parsed_age, parsed_sex, notes


def _provided_person_inputs(age=None, sex=None):
    values = {}
    if age not in (None, ""):
        values["age"] = age
    if sex not in (None, ""):
        values["sex"] = sex
    return values


def _upload_metadata(*, kind=None, tissue=None, age=None, sex=None,
                    sample_id=None, reference_build=None, min_coverage=None,
                    combined_strands=None):
    """Validate public metadata; server-owned paths/models are never accepted."""
    _require_native_worker(kind)
    values = _provided_person_inputs(age, sex)
    if tissue not in (None, ""):
        if tissue not in ("blood", "saliva", "buccal", "other"):
            raise HTTPException(400, "Sample type must be blood, saliva, buccal, or other")
        values["tissue"] = tissue
    if sample_id not in (None, ""):
        if not isinstance(sample_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", sample_id):
            raise HTTPException(400, "Sample label must be 1–80 letters, numbers, dots, underscores, or hyphens")
        values["sample_id"] = sample_id
    if reference_build not in (None, ""):
        if reference_build not in ("GRCh38", "hg38"):
            raise HTTPException(400, "Native methylation currently requires GRCh38 / hg38")
        values["reference_build"] = "GRCh38"
    if kind == "bedmethyl" and "reference_build" not in values:
        raise HTTPException(400, "Confirm the bedMethyl alignment reference build (GRCh38 / hg38)")
    if kind == "pod5" and "sample_id" not in values:
        raise HTTPException(400, "POD5 requires a label for this single sample")
    if min_coverage not in (None, ""):
        if isinstance(min_coverage, bool) or not re.fullmatch(r"[0-9]+", str(min_coverage)):
            raise HTTPException(400, "Minimum methylation coverage must be a positive integer")
        coverage = int(min_coverage)
        if not MIN_COVERAGE <= coverage <= MAX_COVERAGE:
            raise HTTPException(400, f"Minimum methylation coverage must be between {MIN_COVERAGE} and {MAX_COVERAGE}")
        values["min_coverage"] = coverage
    if combined_strands not in (None, ""):
        if combined_strands not in (True, False, "true", "false", "1", "0"):
            raise HTTPException(400, "Combined strands must be true or false")
        values["combined_strands"] = combined_strands in (True, "true", "1")
    return values


def _body_metadata(body, *, kind=None):
    if any(key in body for key in ("reference_fasta", "nanopore_config", "nanopore_vcf", "vcf_path", "model_dir")):
        raise HTTPException(400, "Reference files and calling models are configured by the server")
    return _upload_metadata(kind=kind, **{key: body.get(key) for key in
        ("tissue", "age", "sex", "sample_id", "reference_build", "min_coverage", "combined_strands")})


def _run_and_respond(local, tissue, filename="", *, want_json=False,
                     x_api_key="", age=None, sex=None,
                     sample_id=None, reference_build=None, min_coverage=None,
                     combined_strands=None, prepared_kind=None, samples=None,
                     input_notes=(), auth_checked=False):
    """Shared path for uploads and demos: detect, gate heavy kinds, run, then
    return HTML (human) or JSON (agents/products, key-guarded)."""
    kind = prepared_kind if prepared_kind is not None else detect(local)
    if want_json and not auth_checked:
        _check_api_key(x_api_key)
    metadata = _upload_metadata(kind=kind.value, tissue=tissue, sample_id=sample_id,
                                reference_build=reference_build, min_coverage=min_coverage,
                                combined_strands=combined_strands)
    # A file we cannot classify is a REFUSAL, not an empty report. It used to fall
    # through to the analysis path, produce nothing, and return HTTP 200 with a
    # JSON body — which the page showed as one line of grey text, so a wrong file
    # was indistinguishable from a silent failure.
    if kind == InputKind.UNKNOWN:
        raise UploadError(
            "unrecognised_format",
            "We could not tell what kind of file this is",
            "The upload was read successfully, but its contents do not match any "
            "genotype or methylation format we know how to analyse.",
            hint="If this came from a testing service, upload the original file "
                 "exactly as downloaded — re-saving it from a spreadsheet usually "
                 "strips the header lines the format is identified by.",
            status=415, accepted=True)
    if job_tier(kind) == QUEUED:
        raise UploadError(
            "needs_large_file_upload",
            # labels are already singular nouns ("Illumina IDAT array file"), so
            # they take an article rather than a plural
            f"{_article(kind)} {_KIND_LABEL.get(kind, kind.value)} goes through "
            "the large-file upload",
            f"{_article(kind)} {_KIND_LABEL.get(kind, kind.value)} has to be normalised "
            "before it can be interpreted, which is too heavy for the instant path — "
            "send it through the large-file upload instead.",
            hint="Use the large-file upload, which streams the file in parts and "
                 "hands you a link you can bookmark while it runs.",
            status=413)
    if not tissue:
        with open(local, "r", errors="ignore") as fh:
            header = fh.readline()
        tissue = infer_tissue(filename or os.path.basename(local), header).tissue

    parsed_age, parsed_sex, person_notes = _person_inputs(age, sex)
    analyze_kwargs = {**metadata, "tissue": tissue}
    if parsed_age is not None:
        analyze_kwargs["age"] = parsed_age
    if parsed_sex is not None:
        analyze_kwargs["sex"] = parsed_sex

    # VCF routing: a MULTI-sample VCF is a reconcile-my-tests job (compare);
    # a SINGLE-sample VCF is interpretation (analyze -> ClinVar + traits).
    if kind == InputKind.VCF:
        from biocore.variants.carried import n_samples
        n = samples if samples is not None else n_samples(local)
        res = compare(local) if n >= 2 else analyze(local, **analyze_kwargs)
    else:
        res = analyze(local, **analyze_kwargs)
    res.notes.extend([*person_notes, *input_notes])

    from .explain import explain_promoted
    explain_promoted(res, cache_only=True)

    if want_json:
        return JSONResponse(compose_result_views(
            res, marker_url=_marker_url,
            filename=filename or os.path.basename(local),
        )["json"])

    # A readable file that yielded nothing is a RESULT (200): report_html serves
    # the empty-report page, which says what was recognised and why a valid file
    # can come back empty, instead of a bare JSON object. The inline path returns
    # the document in the response body, so nothing is left on disk — a rendered
    # copy of someone's findings persisting in RESULT_DIR was both an unbounded
    # directory and a privacy leak.
    return HTMLResponse(report_html(
        res, filename=filename or os.path.basename(local),
        scratch=os.path.dirname(local),
        kind_label=_KIND_LABEL.get(kind, kind.value)))


def _run_prepared(local, scratch, tissue=None, **kwargs):
    with prepare_upload(local, scratch, expanded_limit=MAX_UPLOAD_BYTES) as (path, kind, samples, notes):
        return _run_and_respond(path, tissue, filename=os.path.basename(local),
                                prepared_kind=kind, samples=samples, input_notes=notes, **kwargs)


def _bounded_inline(local, scratch, *, want_json, x_api_key, **kwargs):
    if want_json:
        _check_api_key(x_api_key)
    args = {**kwargs, "want_json": want_json, "auth_checked": True}
    if INLINE_DEADLINE <= 0:
        return _run_prepared(local, scratch, **args)
    proc = subprocess.Popen([sys.executable, "-m", "dnareport.inline_job"],
                            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        proc.communicate(json.dumps({"local": local, "scratch": scratch, "kwargs": args}).encode(),
                         timeout=INLINE_DEADLINE)
        if proc.returncode:
            raise HTTPException(503, "Analysis did not finish. Try a queued upload.")
        result = json.loads(Path(scratch, "inline-result.json").read_text())
        if "upload_error" in result:
            err = result["upload_error"]
            raise UploadError(err["code"], err["title"], err["message"], hint=err.get("hint", ""),
                              status=result["status"], accepted="accepted" in err)
        if "error" in result:
            raise HTTPException(result["status"], result["error"])
        return Response(base64.b64decode(result["data"]), media_type=result["type"],
                        status_code=result["status"])
    except subprocess.TimeoutExpired as exc:
        raise UploadError("analysis_timeout", "The instant analysis took too long",
                          "Use the resumable upload to run the analysis in the background.",
                          status=504) from exc
    finally:
        if proc.poll() is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()


def _wants_json(accept: str, fmt: str) -> bool:
    return fmt == "json" or "application/json" in (accept or "")


# Demos are deterministic (fixed bundled inputs), so their rendered HTML is cached
# in-process after the first build — subsequent clicks are instant instead of
# re-running the ~10-13s live-annotation render. JSON requests bypass the cache
# (they're keyed differently and rarely hit). Cleared on process restart.
_DEMO_HTML_CACHE: dict[str, str] = {}


def _cached_demo_html(key: str, build) -> str:
    from biocore.licensing import output_mode
    key = output_mode() + ":" + key
    html = _DEMO_HTML_CACHE.get(key)
    if html is None:
        html = build()
        _DEMO_HTML_CACHE[key] = html
    return html


@app.get("/", response_class=HTMLResponse)
def landing():
    from .reference_demo import CARD, directory, ready
    page = LANDING_HTML.replace("__ONT_ENABLED__", "true" if ONT_UPLOADS_ENABLED else "false")
    email, newsletter = _notification_flags()
    page = (page.replace("__NOTIFY_ENABLED__", "true" if email else "false")
                .replace("__NEWSLETTER_ENABLED__", "true" if newsletter else "false")
                .replace("__NOTIFY_HIDDEN__", "" if email else "hidden")
                .replace("__NEWSLETTER_HIDDEN__", "" if newsletter else "hidden"))
    return HTMLResponse(page.replace("__HG002_CARD__", CARD if ready(directory(RESULT_DIR)) else ""))


@app.get("/disclaimer", response_class=PlainTextResponse)
def disclaimer():
    """The single canonical product disclaimer, bundled as package data."""
    p = Path(__file__).parent / "docs" / "DISCLAIMER.md"
    if p.exists():
        return PlainTextResponse(p.read_text())
    return PlainTextResponse(
        "DNA-Report provides research and educational information about DNA "
        "methylation and genetic variants. It is not a medical device and does "
        "not provide medical advice, diagnosis, or treatment. Findings are labelled "
        "by how much scientific support they have; discuss anything health-related "
        "with a qualified clinician who has your full context.")


@app.get("/explore", response_class=HTMLResponse)
def variant_explorer(variant: str = ""):
    from .explorer import explorer_html
    return HTMLResponse(explorer_html(variant), headers={"Referrer-Policy": "no-referrer", "Cache-Control": "no-store"})


@app.post("/api/variant")
async def variant_evidence(request: Request):
    from .predictions import explore_variant, normalize_variant
    _rate_limit("variant:" + _client_key(request))
    body = await _json_body(request)
    if not isinstance(body, dict) or body.get("reference_build") != "GRCh38":
        raise HTTPException(400, "An explicit GRCh38 reference build is required.")
    if not isinstance(body.get("variant"), str) or len(body["variant"]) > 125:
        raise HTTPException(400, "Supply one variant of at most 125 characters.")
    if not isinstance(body.get("predict", False), bool):
        raise HTTPException(400, "predict must be true or false.")
    if not isinstance(body.get("atlas", False), bool):
        raise HTTPException(400, "atlas must be true or false.")
    try:
        variant = normalize_variant(body["variant"])
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    from biocore.licensing import commercial_mode
    if commercial_mode() and (body.get('predict', False) or body.get('atlas', False)):
        raise HTTPException(403, "Noncommercial API model requests are excluded in commercial output mode. Use evidence lookup for permitted local datasets.")
    def run():
        from .prediction_job import bounded_payload
        with _inflight:
            return bounded_payload(variant, predict=body.get("predict", False), atlas=body.get("atlas", False))
    payload = await run_in_threadpool(run)
    return JSONResponse(payload, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


@app.get("/demo/ai")
def ai_prediction_demo(format: str = ""):
    from .explorer import build_ai_demo, guided_demo_html
    if format not in ("", "html", "json", "markdown", "md"):
        raise HTTPException(400, "Use html, json or markdown")
    result = build_ai_demo()
    if format == "json":
        return JSONResponse(compose_result_views(result)["json"])
    if format in ("markdown", "md"):
        return PlainTextResponse(compose_result_views(result)["markdown"], media_type="text/markdown")
    return HTMLResponse(guided_demo_html(result))


@app.get("/demo/combined")
def demo_combined(format: str = "", accept: str = Header(default=""),
                  x_api_key: str = Header(default="")):
    """A profile with BOTH a methylome and a genome upload, merged into one
    report — so the source (methylome/genome) bubble and filter are exercised.
    Registered before /demo/{kind} so the static path wins."""
    blood = str(_DEMO_DIR / "demo_blood_wholeblood.csv")
    genome = str(_DEMO_DIR / "demo_genome.vcf")
    if not (os.path.exists(blood) and os.path.exists(genome)):
        raise HTTPException(status_code=500, detail="combined demo data not bundled")

    def _build():
        m = analyze(blood, tissue="blood")      # methylome findings + clocks
        g = analyze(genome)                      # genome (ClinVar) findings
        m.findings += g.findings
        m.engines = tuple(dict.fromkeys(list(m.engines) + list(g.engines)))
        m.notes += g.notes
        # The merged report is interpreted, promoted and grouped again as a
        # whole; each half's own promotions would otherwise be lost in the merge.
        from .orchestrate import finish
        finish(m)
        # Recompute the scan summary over BOTH halves. Keeping the methylome's
        # meant the panel described one half of a two-half report — the combined
        # demo printed "43 markers analysed" above 719 finding badges, and read
        # identically to the methylome-only demo, which is how a genome that WAS
        # analysed looked like one that never ran. That panel is the numbers a
        # reader is most likely to trust, so it has to describe what they are
        # looking at.
        m.scan_stats = _scan_stats(blood, m)
        m.scan_stats["input_bytes"] = (os.path.getsize(blood) + os.path.getsize(genome))
        return m

    if _wants_json(accept, format):
        _check_api_key(x_api_key)
        return JSONResponse(compose_result_views(
            _build(), marker_url=_marker_url, filename="combined demo",
        )["json"])
    def _render():
        out = os.path.join(RESULT_DIR, f"{uuid.uuid4().hex}.html")
        _render_full(_build(), out)
        return Path(out).read_text()
    return HTMLResponse(_cached_demo_html("combined", _render))


@app.get("/demo/nanopore/files/{name}")
def nanopore_demo_file(name: str):
    from .nanopore_demo import DATA, DOWNLOADS
    if name not in DOWNLOADS:
        raise HTTPException(404, "Unknown demo fixture")
    filename, media = DOWNLOADS[name]
    return Response((DATA / filename).read_bytes(), media_type=media,
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.get("/demo/nanopore")
def demo_nanopore(format: str = "", accept: str = Header(default="")):
    """Public synthetic exports; uploaded data keeps its existing access controls."""
    from .nanopore_demo import build_demo
    if format not in ("", "html", "json", "markdown", "md"):
        raise HTTPException(400, "Use html, json or markdown")
    if format in ("markdown", "md"):
        return PlainTextResponse(compose_result_views(build_demo(), filename="Synthetic Nanopore demo")["markdown"],
                                 media_type="text/markdown",
                                 headers={"Content-Disposition": 'attachment; filename="nanopore-demo.md"'})
    if _wants_json(accept, format):
        return JSONResponse(compose_result_views(build_demo())["json"])
    return HTMLResponse(_cached_demo_html("nanopore", lambda: report_html(
        build_demo(), filename="Synthetic Nanopore demo")))


@app.get("/demo/hg002/files/{name}")
def hg002_demo_file(name: str):
    from fastapi.responses import FileResponse
    from .reference_demo import FILES, directory, ready
    root = directory(RESULT_DIR)
    if name not in FILES or not ready(root):
        raise HTTPException(404, "Public HG002 artifact is not available")
    from .output_policy import artifact_allowed
    from biocore.licensing import commercial_mode
    if commercial_mode() and name.startswith('report.'):
        if not artifact_allowed((root / name).read_text(), name.rsplit('.', 1)[1]):
            raise HTTPException(409, "This saved demo report must be regenerated for commercial output mode.")
    elif commercial_mode() and name == 'HG002.variant-findings.json.gz':
        import gzip
        if not artifact_allowed(gzip.decompress((root / name).read_bytes()).decode(), 'json'):
            raise HTTPException(409, "This saved findings export must be regenerated for commercial output mode.")
    return FileResponse(root / name, media_type=FILES[name], filename=name)


@app.get("/demo/hg002")
def demo_hg002(format: str = "", accept: str = Header(default="")):
    from fastapi.responses import FileResponse
    from .reference_demo import directory, ready
    if format not in ("", "html", "json", "markdown", "md"):
        raise HTTPException(400, "Use html, json or markdown")
    root = directory(RESULT_DIR)
    if not ready(root):
        raise HTTPException(503, "HG002 reference report has not been installed")
    extension = "json" if _wants_json(accept, format) else "md" if format in ("markdown", "md") else "html"
    media = {"html":"text/html", "json":"application/json", "md":"text/markdown"}[extension]
    from .output_policy import artifact_allowed
    from biocore.licensing import commercial_mode
    if commercial_mode() and not artifact_allowed((root / f"report.{extension}").read_text(), extension):
        raise HTTPException(409, "This saved demo report must be regenerated for commercial output mode.")
    return FileResponse(root / f"report.{extension}", media_type=media)


@app.get("/demo/{kind}")
def demo(kind: str, format: str = "", accept: str = Header(default=""),
         x_api_key: str = Header(default="")):
    """Load a bundled real demo profile and render its report (HTML or JSON)."""
    if kind not in _DEMOS:
        raise HTTPException(status_code=404, detail=f"no demo '{kind}'")
    fname, tissue, _desc = _DEMOS[kind]
    path = str(_DEMO_DIR / fname)
    if not os.path.exists(path):
        raise HTTPException(status_code=500, detail="demo data not bundled")
    want_json = _wants_json(accept, format)
    if want_json:
        return _run_and_respond(path, tissue, filename=fname, want_json=True,
                                x_api_key=x_api_key)
    # cache the deterministic demo HTML so repeat clicks are instant
    def _render():
        resp = _run_and_respond(path, tissue, filename=fname, want_json=False)
        return resp.body.decode("utf-8") if hasattr(resp, "body") else Path(
            resp).read_text()
    return HTMLResponse(_cached_demo_html(f"kind:{kind}", _render))


def _upload_key(prefix, filename):
    # No user filename in object or failure logs. The suffix carries only format.
    suffix = re.search(r"(\.[a-z0-9]{1,16})(\.gz)?$", os.path.basename(filename).lower())
    return f"{prefix}{uuid.uuid4().hex}/sample{suffix.group(0) if suffix else '.txt'}"


def _notification_flags():
    if not NOTIFY_ENABLED or not REQUIRE_MATCHED_WORKERS:
        return NOTIFY_ENABLED, NEWSLETTER_ENABLED
    try:
        q = _queue()
        pools = [_matched_workers(q)]
        if ONT_UPLOADS_ENABLED:
            pools.append(_matched_workers(q, "ont"))
        email = all(rows and all(row.get("notify") for row in rows) for rows in pools)
        newsletter = email and NEWSLETTER_ENABLED and all(
            all(row.get("newsletter") for row in rows) for rows in pools)
        return email, newsletter
    except Exception:
        return False, False


def _notification_intent(email="", newsletter=False):
    if not email and not newsletter:
        return "", False
    enabled, newsletter_enabled = _notification_flags()
    if not enabled:
        return "", False
    address = str(email or "").strip()
    if address and (len(address) > 254 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", address)):
        raise HTTPException(400, "Enter a valid email address, or leave it blank.")
    selected = newsletter is True or (isinstance(newsletter, str) and newsletter in {"1", "true"})
    return address, bool(newsletter_enabled and address and selected)


def _matched_workers(q, pool=""):
    return [row for row in _workers(q, pool)
            if row.get("protocol") == job_state.PROTOCOL and row.get("app_revision") == BUILD_COMMIT]


def _workers(q, pool=""):
    if q is None:
        return []
    rows = []
    for i, key in enumerate(q.scan_iter(match=f"dnareport:worker:{pool or 'default'}:*", count=100)):
        if i >= 64:
            break
        if raw := q.get(key):
            rows.append(json.loads(raw))
    return rows


def _ensure_queue_capacity(kind=None):
    q = _queue()
    if q is None:
        raise HTTPException(503, "The queue is not configured.")
    pool = "ont" if kind in {"modbam", "pod5"} else ""
    queue_name = job_state.queue_name(pool)
    try:
        if BUILD_COMMIT != "unknown" and REQUIRE_MATCHED_WORKERS and not _matched_workers(q, pool):
            raise HTTPException(503, "A compatible analysis worker is not available. Try again shortly.",
                                headers={"Retry-After": "60"})
        if q.llen(queue_name) >= job_state.QUEUE_MAX:
            raise HTTPException(503, "The analysis queue is full. Try again shortly.", headers={"Retry-After": "60"})
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(503, "The analysis queue is unavailable.") from exc
    return q, queue_name


def _enqueue_job(r2_key: str, kind: str, n_samples: int = 1,
                 notify_email: str = "", newsletter: bool = False,
                 explain_backend: str | None = None, age=None, sex=None,
                 tissue=None, sample_id=None, reference_build=None,
                 min_coverage=None, combined_strands=None, *, receipt=None, upload_lease=None) -> job_state.Receipt:
    if not isinstance(kind, str) or kind not in _QUEUE_KINDS:
        raise HTTPException(400, "Unknown upload kind.")
    file_kind = _advisory_kind(r2_key)
    if file_kind in {"modbam", "pod5"}:
        kind = file_kind
    _require_native_worker(kind)
    metadata = _upload_metadata(kind=kind, tissue=tissue, sample_id=sample_id,
                                reference_build=reference_build, min_coverage=min_coverage,
                                combined_strands=combined_strands)
    q = _queue()
    if q is None:
        raise HTTPException(503, "The queue is not configured.")
    pool = "ont" if kind in {"modbam", "pod5"} else ""
    queue_name = job_state.queue_name(pool)
    receipt = receipt or job_state.Receipt.new()
    parsed_age, parsed_sex, person_notes = _person_inputs(age, sex)
    job = {**metadata, "job_id": receipt.job_id, "protocol": job_state.PROTOCOL,
           "r2_key": r2_key, "kind": kind, "explain_backend": explain_backend,
           "app_revision": BUILD_COMMIT,
           "age": parsed_age, "sex": parsed_sex}
    if upload_lease:
        job["upload_lease"] = upload_lease
    if person_notes:
        job["input_notes"] = person_notes
    email, opted_in = _notification_intent(notify_email, newsletter)
    if email:
        job.update(notify_email=email, newsletter=opted_in,
                   notify_claim=receipt.body()["claim_url"])
    try:
        if BUILD_COMMIT != "unknown" and REQUIRE_MATCHED_WORKERS and not _matched_workers(q, pool):
            raise HTTPException(503, "A compatible analysis worker is not available. Try finishing again shortly.",
                                headers={"Retry-After": "60"})
        admitted = job_state.enqueue(q, queue_name, receipt, json.dumps(job))
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(503, "The analysis queue is unavailable.") from exc
    if admitted == 0:
        raise HTTPException(503, "The analysis queue is full. Try finishing again shortly.",
                            headers={"Retry-After": "60"})
    if admitted < 0:
        raise HTTPException(409, "This upload could not be associated with a job.")
    return receipt


def _upload_queue():
    q = _queue()
    if not R2_ENDPOINT or q is None or not ALWAYS_QUEUE:
        raise HTTPException(503, "Direct storage upload requires the analysis queue.")
    return q


def _upload_kind(filename, kind):
    inferred = _advisory_kind(filename)
    if inferred in {"modbam", "pod5", "bedmethyl"}:
        return inferred
    if kind is None:
        return inferred
    if not isinstance(kind, str) or kind not in _QUEUE_KINDS:
        raise HTTPException(400, "Unknown upload kind.")
    return kind


def _init_upload(request, body, *, flow, ceiling, part_size):
    filename = body.get("filename")
    if not isinstance(filename, str) or len(filename) > 512 or not _extension_supported(filename):
        raise UploadError("unsupported_format", "We do not have a parser for this kind of file",
                          "Upload a supported genotype or methylation export.",
                          status=415, accepted=True)
    kind = _upload_kind(filename, body.get("kind"))
    _body_metadata(body, kind=kind)
    size = body.get("size")
    if type(size) is not int or size < 1:
        raise HTTPException(400, "The file size must be a positive integer.")
    if size > ceiling:
        raise UploadError("too_large", "The file exceeds the upload limit",
                          "Use the multipart uploader for larger files when supported.", status=413)
    q = _upload_queue()
    storage = None
    session = None
    try:
        _ensure_queue_capacity(kind)
        prefix = R2_INLINE_PREFIX if flow == "direct" else R2_QUEUED_PREFIX
        session = upload_sessions.reserve(q, owner=_client_key(request), size=size,
                                          key=_upload_key(prefix, filename), kind=kind,
                                          part_size=part_size or size, flow=flow)
        if not session:
            raise HTTPException(429, "Too many active uploads or reserved bytes. Finish or cancel an upload first.",
                                headers={"Retry-After": "60"})
        storage = _r2_client()
        session.document["upload_id"] = storage.create_multipart_upload(
            Bucket=R2_INCOMING_BUCKET, Key=session.document["key"])["UploadId"]
        session.save(q)
        return storage, session
    except HTTPException:
        raise
    except Exception as exc:
        if session:
            if storage and session.document.get("upload_id"):
                with contextlib.suppress(Exception):
                    storage.abort_multipart_upload(**_multipart_args(session))
            with contextlib.suppress(Exception):
                session.release(q, forget=True)
        logging.getLogger(__name__).warning("Upload initialization failed (%s)", type(exc).__name__)
        raise HTTPException(503, "Could not start storage upload. Try again shortly.") from exc


def _multipart_args(session):
    return {"Bucket": R2_INCOMING_BUCKET, "Key": session.document["key"],
            "UploadId": session.document["upload_id"]}


def _sign_parts(storage, session, parts):
    if (not isinstance(parts, list) or not 1 <= len(parts) <= 100
            or any(type(n) is not int for n in parts)):
        raise HTTPException(400, "Supply between 1 and 100 integer part numbers.")
    try:
        lengths = {n: session.part_length(n) for n in parts}
    except ValueError as exc:
        raise HTTPException(400, "A part is outside the declared file.") from exc
    # Browsers attach Content-Length from the Blob. The signature binds that
    # exact length, so a signed operation cannot consume more bytes than reserved.
    return {str(n): storage.generate_presigned_url(
        "upload_part", Params={**_multipart_args(session), "PartNumber": n,
                               "ContentLength": length}, ExpiresIn=900)
            for n, length in lengths.items()}


def _session(request, body, flow):
    q = _upload_queue()
    try:
        found = upload_sessions.load(q, body.get("session_id"), request.headers.get("X-Upload-Token"))
    except Exception as exc:
        raise HTTPException(503, "Upload state is temporarily unavailable.") from exc
    if not found or found.document["flow"] != flow:
        raise HTTPException(404, "This upload session is expired or could not be found.")
    _require_native_worker(found.document["kind"])
    return q, found


def _public_session(session):
    return {"session_id": session.id, "upload_token": session.token,
            "part_size": session.document["part_size"], "expires": session.document["expires"]}


@app.post("/upload/sign")
async def upload_sign(request: Request):
    _rate_limit(_client_key(request))
    body = await _json_body(request)
    def create():
        storage, session = _init_upload(request, body, flow="direct", ceiling=INLINE_R2_MAX, part_size=None)
        return {**_public_session(session), "url": _sign_parts(storage, session, [1])["1"],
                "expires_in": 900}
    return await run_in_threadpool(create)


@app.post("/upload/multipart/create")
async def multipart_create(request: Request):
    _rate_limit(_client_key(request))
    body = await _json_body(request)
    _, session = await run_in_threadpool(_init_upload, request, body, flow="multipart",
                                         ceiling=MULTIPART_MAX, part_size=R2_PART_SIZE)
    return _public_session(session)


@app.post("/upload/multipart/sign")
async def multipart_sign(request: Request):
    _rate_limit(_client_key(request))
    body = await _json_body(request)
    def sign():
        q, session = _session(request, body, "multipart")
        if job_state.state(q, session.receipt.job_id):
            raise HTTPException(409, "This upload already has an analysis job.")
        return {"urls": _sign_parts(_r2_client(), session, body.get("parts")), "expires_in": 900}
    return await run_in_threadpool(sign)


def _uploaded_parts(storage, session):
    parts = {}
    marker = None
    while True:
        args = _multipart_args(session)
        if marker is not None:
            args["PartNumberMarker"] = marker
        page = storage.list_parts(**args)
        for part in page.get("Parts", ()):
            n = part["PartNumber"]
            try:
                good = part["Size"] == session.part_length(n)
            except ValueError:
                good = False
            if good:
                parts[n] = part["ETag"]
        if not page.get("IsTruncated"):
            return parts
        following = page.get("NextPartNumberMarker")
        if following is None or following == marker:
            raise ResultUnavailable("Invalid part listing.")
        marker = following


@app.post("/upload/multipart/status")
async def multipart_status(request: Request):
    _rate_limit(_client_key(request))
    body = await _json_body(request)
    def status():
        q, session = _session(request, body, "multipart")
        try:
            if job_state.state(q, session.receipt.job_id):
                return session.receipt.body()
            storage = _r2_client()
            if _completed_length(storage, session) == session.document["size"]:
                return {"parts": [], "status": "uploaded"}
            return {"parts": sorted(_uploaded_parts(storage, session)), "status": "uploading"}
        except Exception as exc:
            raise HTTPException(503, "Could not check storage progress. Keep the session and try again.") from exc
    return await run_in_threadpool(status)


def _completed_length(storage, session):
    try:
        info = storage.head_object(Bucket=R2_INCOMING_BUCKET, Key=session.document["key"])
        return info["ContentLength"]
    except Exception as exc:
        if _object_missing(exc):
            return None
        raise


def _finalize_upload(request, body, flow, explain_backend=None):
    q, session = _session(request, body, flow)
    receipt = session.receipt
    try:
        with q.lock(session.store_key + ":lock", timeout=120, blocking_timeout=2):
            session = upload_sessions.load(q, session.id, session.token)
            if session is None:
                raise HTTPException(404, "This upload session is expired or could not be found.")
            if job_state.state(q, receipt.job_id):
                return receipt
            kind = session.document["kind"]
            metadata = _body_metadata(body, kind=kind)
            notify_email, newsletter = _notification_intent(body.get("notify_email"), body.get("newsletter"))
            storage = _r2_client()
            size = _completed_length(storage, session)
            if size is None:
                parts = _uploaded_parts(storage, session)
                if len(parts) != session.count:
                    raise HTTPException(409, "The file is not fully uploaded. Resume the remaining parts first.")
                storage.complete_multipart_upload(
                    **_multipart_args(session),
                    MultipartUpload={"Parts": [{"PartNumber": n, "ETag": parts[n]} for n in sorted(parts)]})
                size = _completed_length(storage, session)
            if size != session.document["size"]:
                if size is None:
                    raise HTTPException(503, "Storage has not confirmed the completed upload. Try finishing again.")
                storage.delete_object(Bucket=R2_INCOMING_BUCKET, Key=session.document["key"])
                session.release(q, forget=True)
                raise HTTPException(413, "The completed file does not match the reserved size.")
            result = _enqueue_job(session.document["key"], kind, notify_email=notify_email,
                                  newsletter=newsletter, explain_backend=explain_backend,
                                  receipt=receipt, upload_lease=session.document["lease"], **metadata)
            return result
    except HTTPException:
        raise
    except Exception as exc:
        logging.getLogger(__name__).warning("Upload finalization unavailable (%s)", type(exc).__name__)
        raise HTTPException(503, "Could not finish the upload. Keep this session and try again.",
                            headers={"Retry-After": "5"}) from exc


@app.post("/upload/multipart/complete")
async def multipart_complete(request: Request):
    _rate_limit(_client_key(request))
    body = await _json_body(request)
    return _queued_response(await run_in_threadpool(_finalize_upload, request, body, "multipart"))


@app.post("/upload/multipart/cancel")
async def multipart_cancel(request: Request):
    _rate_limit(_client_key(request))
    body = await _json_body(request)
    def cancel():
        q, session = _session(request, body, "multipart")
        try:
            with q.lock(session.store_key + ":lock", timeout=120, blocking_timeout=2):
                session = upload_sessions.load(q, session.id, session.token)
                if session is None:
                    return Response(status_code=204)
                if job_state.state(q, session.receipt.job_id):
                    raise HTTPException(409, "This upload already has an analysis job.")
                storage = _r2_client()
                try:
                    storage.abort_multipart_upload(**_multipart_args(session))
                except Exception as exc:
                    if not _object_missing(exc):
                        raise
                storage.delete_object(Bucket=R2_INCOMING_BUCKET, Key=session.document["key"])
                session.release(q, forget=True)
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(503, "Cancellation could not be confirmed. Try again.") from exc
        return Response(status_code=204)
    return await run_in_threadpool(cancel)


@app.post("/analyze/r2")
async def analyze_r2(request: Request, explain: str = "", x_api_key: str = Header(default="")):
    _rate_limit(_client_key(request))
    body = await _json_body(request)
    backend = _requested_explain_backend(explain, x_api_key)
    return _queued_response(await run_in_threadpool(_finalize_upload, request, body, "direct", backend))


@app.get("/health")
def health():
    """Liveness + what this instance can actually do, so an operator can tell a
    standalone box from a queue-backed one without reading its env — and which
    build it is running, so a deploy can be confirmed with one request instead of
    grepping a rendered report for markers."""
    from .reference_demo import directory, ready
    reference_demos = ["hg002"] if ready(directory(RESULT_DIR)) else []
    compatible = None
    if REQUIRE_MATCHED_WORKERS:
        try:
            compatible = bool(_matched_workers(_queue()))
        except Exception:
            compatible = False
    return {"status": "ok", "job_protocol": job_state.PROTOCOL, "version": __version__, "commit": BUILD_COMMIT,
            "built": BUILD_TIME, "queue": queue_enabled(),
            "json_api": bool(API_KEYS), "demos": sorted(list(_DEMOS) + ["combined", "nanopore", "ai"] + reference_demos),
            "native_uploads_enabled": ONT_UPLOADS_ENABLED,
            "compatible_worker": compatible}


@app.get("/metrics")
def metrics(x_api_key: str = Header(default="")):
    """Counters, for answering 'is someone hammering us' without SSH.

    Key-gated rather than public: the per-tenant counts say who our consumers
    are and how much they use, which is not something to publish. It is not
    Prometheus format — a scraper that can read JSON can read this, and adding
    an exposition format would be the only reason to take a dependency.

    `scope` says whether the numbers are shared across workers (Redis-backed) or
    just this process's view. Build a threshold alert on 'process' numbers and it
    will flap, because consecutive scrapes hit different workers.
    """
    _check_api_key(x_api_key)
    counters, scope = _read_counters()
    try:
        q = _queue()
        workers = {"default": _workers(q), "ont": _workers(q, "ont")}
    except Exception:
        workers = None
    return {"scope": scope,
            "uptime_s": round(_time.time() - _STARTED, 1),
            "inflight": _inflight.count,
            "inflight_limit": _inflight.limit,
            "rate_max": _RATE_MAX,
            "rate_window_s": _RATE_WINDOW,
            "counters": counters, "workers": workers}


@app.get("/api/openapi.json")
def api_openapi(x_api_key: str = Header(default="")):
    """OpenAPI schema for the JSON API — key-gated (the API itself is key-gated,
    so its docs are too). Rate-limited like any JSON request."""
    _check_api_key(x_api_key)
    from fastapi.openapi.utils import get_openapi
    return JSONResponse(get_openapi(title="DNA-Report API", version="1.0",
                                    description="Content-negotiated JSON API. Send "
                                    "Accept: application/json or ?format=json with a "
                                    "valid X-API-Key to /analyze, "
                                    "/demo/{kind}, /demo/combined.",
                                    routes=app.routes))


@app.get("/api/docs", response_class=HTMLResponse)
def api_docs():
    """Render the first-party API schema viewer without putting keys in URLs."""
    if not API_KEYS:
        _check_api_key("")
    return HTMLResponse(pages.api_docs_page())


@app.post("/analyze")
async def analyze_inline(request: Request,
                         file: UploadFile = File(...), tissue: str = Form(default=""),
                         age: str = Form(default=""), sex: str = Form(default=""),
                         sample_id: str = Form(default=""), reference_build: str = Form(default=""),
                         min_coverage: str = Form(default=""), combined_strands: str = Form(default=""),
                         notify_email: str = Form(default=""),
                         newsletter: str = Form(default=""),
                         format: str = "", accept: str = Header(default=""),
                         x_api_key: str = Header(default="")):
    """Small inline uploads only. Returns HTML by default, or JSON (key-guarded)
    when the client sends Accept: application/json or ?format=json.

    Consumer exports arrive as ZIPs (23andMe, AncestryDNA, MyHeritage and FTDNA
    all hand the user one), so an archive is unwrapped here and the genotype file
    inside it is what gets analysed. The browser also unwraps before sending —
    this is the backstop for API callers.
    """
    _count("route:/analyze")
    # This route was the only expensive one with NO limit of any kind: an
    # anonymous caller could run the box flat with a loop, and nothing recorded
    # that it had happened. Keyed callers are bucketed by tenant inside
    # _check_api_key; anonymous ones are bucketed by their real client IP here.
    _rate_limit(_client_key(request))
    # Shed BEFORE reading the body: refusing after streaming 180 MB to disk has
    # already spent the resource the guard exists to protect.
    with _inflight:
        display = os.path.basename(file.filename or "upload")
        if display in {"", ".", ".."}:
            raise HTTPException(400, "A file name is required.")
        _require_native_worker(_advisory_kind(display))
        scratch = tempfile.mkdtemp(prefix="dnr-web-")
        # The scratch dir holds the caller's raw genotype data and MUST NOT outlive
        # the request. Every report and refusal page this service prints says the
        # uploaded file is deleted after processing; without the finally below that
        # promise was false, and the front door accumulated one directory of
        # someone's genome per upload, forever. On the archive path both copies are
        # in here (the original .zip and the member extracted from it).
        try:
            # basename() so a crafted filename cannot write outside the scratch dir
            local = os.path.join(scratch, display)
            await stream_to_disk(file, local)

            want_json = _wants_json(accept, format)
            if _queue_is_usable() and not want_json:
                kind = _advisory_kind(display)
                if kind == "array_genotype" and display.lower().endswith((".txt", ".csv", ".tsv")):
                    def identify():
                        with prepare_upload(local, scratch, expanded_limit=MAX_UPLOAD_BYTES) as info:
                            return info[1].value
                    kind = await run_in_threadpool(identify)
                metadata = _upload_metadata(kind=kind, tissue=tissue, age=age, sex=sex,
                                            sample_id=sample_id, reference_build=reference_build,
                                            min_coverage=min_coverage, combined_strands=combined_strands)
                key = _upload_key(R2_QUEUED_PREFIX, display)
                _notification_intent(notify_email, newsletter)
                def accept_file():
                    _ensure_queue_capacity(kind)
                    storage = _r2_client()
                    storage.upload_file(local, R2_INCOMING_BUCKET, key)
                    # Do not destroy the object on an ambiguous Redis response.
                    # Lifecycle expiry sweeps a confirmed or suspected orphan.
                    return _enqueue_job(key, kind, 1, notify_email, newsletter, **metadata)
                return _queued_response(await run_in_threadpool(accept_file))

            return await run_in_threadpool(
                _bounded_inline, local, scratch, tissue=tissue or None,
                want_json=want_json, x_api_key=x_api_key, age=age, sex=sex,
                sample_id=sample_id, reference_build=reference_build,
                min_coverage=min_coverage, combined_strands=combined_strands)
        except UploadError as exc:
            # name the file the user actually chose, so the refusal page can show it
            exc.filename = exc.filename if getattr(exc, "filename", "") else display
            raise
        finally:
            # _run_and_respond has already read the rendered report into the response
            # body, so nothing here is still needed once the request is answered.
            shutil.rmtree(scratch, ignore_errors=True)


@app.post("/enqueue")
def enqueue(
    payload: dict,
    authorization: str = Header(default=""),
    explain: str = "",
    x_api_key: str = Header(default=""),
    ):
    """Called by the R2 upload Worker (not reviewers). Push a heavy job."""
    if not ENQUEUE_TOKEN or not hmac.compare_digest(authorization.encode(), f"Bearer {ENQUEUE_TOKEN}".encode()):
        raise HTTPException(status_code=401, detail="bad enqueue token")
    if (not isinstance(payload.get("r2_key"), str) or not isinstance(payload.get("kind"), str)
            or payload.get("kind") not in _QUEUE_KINDS):
        raise HTTPException(400, "r2_key and a supported kind are required")
    _require_own_key(payload["r2_key"])
    metadata = _body_metadata(payload, kind=payload["kind"])
    # Optional, UNBUNDLED consent (see the upload form): a user may give an email
    # ONLY to be notified their report is ready, and SEPARATELY opt in to the
    # newsletter. The two are independent — an email for delivery is never added
    # to a mailing list unless `newsletter` is also true. Both default off.
    backend = _requested_explain_backend(explain, x_api_key)
    job_id = _enqueue_job(
        payload["r2_key"],
        payload["kind"],
        payload.get("n_samples", 1),
        payload.get("notify_email") or "",
        payload.get("newsletter"),
        explain_backend=backend,
        **metadata,
    )
    return job_id.body()


# A queued job that has produced no report after this long is treated as never
# coming, and the claim link says so instead of refreshing for ever.
JOB_OVERDUE_SECONDS = int(os.environ.get("DNAREPORT_JOB_OVERDUE_SECONDS", "1800"))
# How much of the dead-letter list to search for a specific job. Bounded because
# this runs on every poll of every claim link.
_DEAD_LETTER_SCAN = 500


def _queue_is_usable() -> bool:
    """Whether an upload can actually be handed to a worker right now.

    ALWAYS_QUEUE is an intent; this is the capability. Without a queue backend or
    an object store there is nowhere to put the job or the file, and the inline
    path is the only thing that can answer at all — standalone deployments and the
    test suite run exactly like that, so queueing must degrade rather than fail.
    """
    return bool(ALWAYS_QUEUE and R2_ENDPOINT and queue_enabled())


def _advisory_kind(name: str) -> str:
    """A `kind` label for the job record, from the filename.

    Advisory on purpose: the worker re-detects the real type from the file's
    contents, so this never decides how the file is analysed. It exists so an
    operator reading the queue can tell what is in it.
    """
    n = (name or "").lower().removesuffix(".gz")
    for ext, kind in ((".vcf", "vcf"), (".idat", "idat"), (".bam", "modbam"),
                      (".modbam", "modbam"), (".pod5", "pod5"),
                      (".bed", "bedmethyl"), (".bedmethyl", "bedmethyl"), (".csv", "beta_matrix")):
        if n.endswith(ext):
            return kind
    return "array_genotype"


def _queued_response(receipt):
    return JSONResponse(receipt.body())


def _job_waited(job_id: str) -> float | None:
    """Seconds since this job was accepted, or None if we never recorded it
    (a job queued before this was added, or no queue configured)."""
    q = _queue()
    if q is None:
        return None
    try:
        raw = q.get(f"dnareport:queued:{job_id}")
        return max(0.0, _time.time() - float(raw)) if raw else None
    except Exception as exc:
        raise ResultUnavailable from exc


def _job_dead_lettered(job_id: str) -> str | None:
    """The recorded error if this job reached the dead-letter list, else None.

    A job the workers have given up on is a definite answer, and the claim link
    should give it immediately rather than waiting out the overdue timeout.
    """
    q = _queue()
    if q is None:
        return None
    try:
        for raw in q.lrange("dnareport:failed", -_DEAD_LETTER_SCAN, -1):
            job = json.loads(raw)
            if job.get("job_id") == job_id:
                return str(job.get("_error") or "The analysis stopped with an error.")
    except Exception:
        return None
    return None


def _requested_format(fmt: str, accept: str) -> str:
    """Which published format a claim link is being asked for.

    Explicit `?format=` wins over Accept, because Accept is often set by something
    other than the caller (a browser sends a long list) while the query string is
    always deliberate.
    """
    f = (fmt or "").strip().lower()
    if f in ("md", "markdown"):
        return "md"
    if f == "json":
        return "json"
    if f == "html":
        return "html"
    a = (accept or "").lower()
    if "application/json" in a:
        return "json"
    if "text/markdown" in a:
        return "md"
    return "html"


_STATUS = {
    "queued": (202, "Preparing your report", "Your file is waiting for analysis."),
    "running": (202, "Preparing your report", "Your file is being analyzed."),
    "not_found": (404, "Report not found", "Check that you have the complete private claim link."),
    "expired": (410, "Report access ended", "This report has expired or access was revoked."),
    "failed": (500, "This analysis stopped", "Check your input requirements before trying again."),
    "overdue": (504, "Analysis is taking longer than expected",
                "Keep your private claim link. You can check again later."),
    "unavailable": (503, "Report service temporarily unavailable",
                    "Keep your private claim link and try again shortly."),
    "blocked": (409, "Report unavailable in this output mode",
                "Regenerate the report under the current output mode."),
}
_SAFE_FAILURES = {
    "unrecognised_format": "The upload did not match a supported format. Try the original vendor export.",
    "unreadable_archive": "The compressed file could not be read. Check that the export is complete.",
    "unreadable_vcf": "The VCF header could not be read. Check that the export is complete.",
    "vcf_without_samples": "The VCF did not contain per-sample genotype columns.",
    "input_limit": "The input exceeds the supported analysis limits. Try a smaller file.",
    "timeout": "The analysis exceeded its time limit. Try a smaller file.",
}
_REPORT_COOKIE = "dnr_report"


def _lookup_state(job_id):
    q = _queue()
    return q, job_state.state(q, job_id) if q is not None else {}


def _private_report(job_id, token, fmt):
    def answer(status, detail=None, **extra):
        return status, {"detail": detail or _STATUS[status][2], **extra}
    if not job_state.JOB_ID.fullmatch(job_id):
        return answer("not_found")
    try:
        q, state = _lookup_state(job_id)
        if state:
            if not job_state.authorized(state, token):
                return answer("not_found")
            phase = state["status"]
            if phase == "revoked" or int(state["expires"]) <= _time.time():
                return answer("expired")
            elapsed = max(0, int(_time.time()) - int(state["created"]))
            if phase == "failed":
                return answer("failed", _SAFE_FAILURES.get(state.get("reason")))
            if phase in {"queued", "running"}:
                return (answer("overdue") if elapsed > job_state.PENDING_LIMIT
                        else answer(phase, waited_seconds=elapsed, retry_after_seconds=15))
        else:
            # Legacy links remain valid only for jobs recorded by the old app.
            # Never fall back to storage when state service is unreachable.
            waited = _job_waited(job_id)
            if waited is None:
                return answer("not_found")
            if waited >= job_state.REPORT_TTL:
                return answer("expired")
        body = _r2_result_html(job_id, fmt)
        if body is not None:
            from .output_policy import artifact_allowed
            return ("ready", body) if artifact_allowed(body, fmt) else answer("blocked")
        if state:
            # Worker marked all exports as written. A missing export is an
            # operational fault until the retention deadline, not pending.
            return answer("unavailable")
        if _job_dead_lettered(job_id):
            return answer("failed")
        if waited > job_state.PENDING_LIMIT:
            return answer("overdue")
        return answer("queued", waited_seconds=int(waited), retry_after_seconds=15)
    except Exception as exc:
        logging.getLogger(__name__).warning("Report status unavailable (%s)", type(exc).__name__)
        return answer("unavailable")


def _report_token(request):
    return request.headers.get("X-Report-Token") or request.cookies.get(_REPORT_COOKIE, "")


def _require_report_access(job_id, token):
    if not job_state.JOB_ID.fullmatch(job_id):
        raise HTTPException(404, "Report not found.")
    try:
        q, state = _lookup_state(job_id)
    except Exception as exc:
        raise HTTPException(503, "The report service is temporarily unavailable.") from exc
    if not state or not job_state.authorized(state, token):
        raise HTTPException(404, "Report not found.")
    if state["status"] == "revoked" or int(state["expires"]) <= _time.time():
        raise HTTPException(410, "Report access ended.")
    return q, state


@app.get("/claim/{job_id}", response_class=HTMLResponse)
def claim_report(job_id: str):
    if not job_state.JOB_ID.fullmatch(job_id):
        raise HTTPException(404, "Report not found.")
    return pages.claim_page(job_id)


@app.post("/result/{job_id}/session")
def redeem_report(job_id: str, request: Request):
    _rate_limit("claim:" + _client_key(request))
    token = _report_token(request)
    _, state = _require_report_access(job_id, token)
    response = Response(status_code=204)
    response.set_cookie(_REPORT_COOKIE, token,
                        max_age=max(1, int(state["expires"]) - int(_time.time())),
                        path="/result/" + job_id, secure=True, httponly=True, samesite="strict")
    return response


@app.get("/result/{job_id}/link")
def report_claim_link(job_id: str, request: Request):
    token = _report_token(request)
    _require_report_access(job_id, token)
    return {"claim_url": job_state.Receipt(job_id, token).body()["claim_url"]}


@app.delete("/result/{job_id}")
def revoke_report(job_id: str, request: Request):
    if (not request.headers.get("X-Report-Token") and
            request.headers.get("Sec-Fetch-Site") != "same-origin"):
        raise HTTPException(403, "Use the report access page or the X-Report-Token header.")
    q, _ = _require_report_access(job_id, _report_token(request))
    q.hset(job_state.state_key(job_id), mapping={"status": "revoked"})
    response = Response(status_code=204)
    response.delete_cookie(_REPORT_COOKIE, path="/result/" + job_id, secure=True,
                           httponly=True, samesite="strict")
    return response


@app.get("/result/{job_id}")
def result(job_id: str, request: Request, format: str = "", accept: str = Header(default="")):
    fmt = _requested_format(format, accept)
    status, body = _private_report(job_id, _report_token(request), fmt)
    if status == "ready":
        headers = {}
        if fmt != "html":
            headers["Content-Disposition"] = f'attachment; filename="{job_id}.{fmt}"'
        elif _report_token(request):
            body = pages.report_access_panel(body, job_id)
        return Response(body, media_type=report_content_type(fmt), headers=headers)
    code, title, _ = _STATUS[status]
    headers = {"Retry-After": "15"} if code == 202 else {}
    if fmt != "html":
        return JSONResponse({"status": status, **body}, status_code=code, headers=headers)
    if code == 202:
        html = pages.waiting_page(job_id, body.get("waited_seconds"), private_claim=bool(_report_token(request)))
        if _report_token(request):
            html = pages.report_access_panel(html, job_id)
    else:
        html = pages.result_state_page(title, body["detail"])
    return HTMLResponse(html, status_code=code, headers=headers)
