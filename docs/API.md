# DNA-Report JSON API

Base URL: `https://dna.goodancestor.com`

The public landing page and uploads do not require an account. Private queued
reports have a report-specific credential for every format. The synchronous JSON
API requires a partner key and returns `503` when no key has been configured.

## Authentication

Send the key as a header:

```
X-API-Key: <your key>
```

Query-string API keys are no longer accepted. In the browser, `/api/docs`
loads the protected OpenAPI schema from the same origin using the header.

Ask for JSON with either `Accept: application/json` or `?format=json`. Both
select the same output; `format` is a **query parameter**, not a form field, which
is the usual first thing to get wrong on the multipart route.

| Response | Meaning |
|---|---|
| `503` | No key is configured on this instance. The JSON API is switched off. |
| `401` | The key was missing or is not one we issued. |
| `429` | Your key's rate budget is spent. Back off and retry. |

Keys are per-consumer. Rate budget and usage counts are tracked per key, so one
consumer running hot cannot spend another's allowance.

## Analysing a file

```bash
curl -sS https://dna.goodancestor.com/analyze \
  -H "X-API-Key: $DNA_REPORT_KEY" \
  -H "Accept: application/json" \
  -F "file=@genome.txt"
```

Multipart fields: `file` (required), `tissue` (optional; only meaningful for
methylation input, and inferred from the file when omitted).

Accepted: 23andMe / AncestryDNA / MyHeritage / FTDNA genotype exports, VCF,
bedMethyl, methylation beta-value tables. Up to 180 MB.

**Compressed uploads do not work on this route.** A `.zip` or `.gz` in a
multipart body is rejected at the CDN edge with a `403` block page before it ever
reaches us — the edge refuses high-entropy bodies it cannot parse, and a
compressed genome is exactly that. Decompress before sending, or use the
presigned-upload route below.

### Compressed and large files

New uploads use scoped sessions. The browser uses multipart even for smaller
compressed files. Keep upload tokens and report tokens out of logs.

1. `POST /upload/multipart/create` with `filename`, exact integer `size` in bytes
   and optional input metadata. Save `session_id`, `upload_token`, `part_size`
   and `expires`. Sessions normally last 24 hours. The default cap is 4 GiB.
2. `POST /upload/multipart/sign` with `session_id` and a batch of `parts`
   (1-based integers). Authenticate this and all later session requests with
   `X-Upload-Token`. PUT each part directly to the returned URL using exactly
   the declared part length. The last part can be shorter. URLs last 15 minutes.
3. `POST /upload/multipart/complete` with `session_id` and optional metadata and
   notification preferences. The server verifies parts directly with storage.
   The response includes `job_id`, `claim_url` and `report_token`.
   Retrying completion after a network or queue failure returns the same job.
4. Resume with `POST /upload/multipart/status`, which reports completed part
   numbers, an assembled upload waiting for completion, or the existing claim.
   `POST /upload/multipart/cancel` cancels a session before it has been queued.

For single-request PUTs up to 64 MiB, `POST /upload/sign` returns the same
session fields and the one presigned `url`. Complete it via `POST /analyze/r2`
with `session_id` and `X-Upload-Token`. Both paths are asynchronous.
Older object-key and upload-ID request bodies no longer finalize uploads.

### Getting the report as data

Give a browser the full private `claim_url`, including its fragment. The
browser exchanges that secret for a cookie scoped to the report. The report page
can copy the original link or revoke access. Existing valid legacy links still
work through their retention window.

For programmatic reads send `X-Report-Token` with `GET /result/{job_id}`.
Request HTML, `?format=json`, or `?format=md`. The API key does not grant access
to reports. `DELETE /result/{job_id}` with the report token revokes access
without changing object retention. Ordinary results expire after 30 days.

| Status | Meaning |
|---|---|
| `200` | The requested report format is ready. |
| `202` | Queued or running. Honor `Retry-After`. |
| `404` | Unknown report or incorrect credential. |
| `410` | Expired or revoked. |
| `500` | The analysis stopped. The response gives a safe next step. |
| `503` | Status or result storage is temporarily unavailable. Keep the claim and retry. |
| `504` | The job is overdue. Keep the claim and check again later. |

## For agents: MCP

There is an MCP server at **`https://dna.goodancestor.com/mcp/`** — note the
trailing slash; `/mcp` answers 307 to it, which a following client handles and a
non-following one does not. Protocol revision `2026-07-28` (stateless), and no
authentication: the report id is the capability, exactly as it is for the page.

| Tool | What it does |
|---|---|
| `get_report_summary(report_id)` | Counts by tier and topic, databases consulted, the strongest findings, and whether the report is complete. Call this first. |
| `get_findings(report_id, tier, gene, topic, limit, offset)` | Query the findings. Ordered strongest-evidence-first, paged at 50. |

For new claims, pass `report_id` as `<job_id>.<report_token>`. Legacy claims use their original 32-hex ID.

**Every findings response carries `bounded` and `limits`.** When `bounded` is
true the report itself is a truncated view — a consumer array commonly yields
hundreds of thousands of GWAS associations and the report keeps the strongest
1,000 — and no amount of paging reaches what was left out. Say so rather than
presenting the page you have as the whole set.

A report that is not ready answers with a status rather than an empty result:
`working` (with `retry_after_seconds`), `failed`, `overdue` or `not_found`. Only
`working` is worth retrying.

## Two client gotchas

Python's **stdlib `urllib` is blocked at the edge** — its default User-Agent
matches a browser-integrity signature and every request returns `403` with
Cloudflare error `1010`, before it reaches us. `requests`, `httpx` and `curl` are
all fine. If you must use `urllib`, set an explicit `User-Agent`.

Sustained request rates are capped both at the edge and in the app. The app
answers `429` with your key named in its own counters; the edge answers `403`.

## Response

`200` with a versioned object. `schema_version` is currently `1.2`; additions are
made without a major bump, so read fields by name rather than assuming a shape.
Findings carry `marker`, `description`, `tier`, `magnitude` (0-10),
`direction` where the source asserts one, and resolved `links`.

**Read `scan_stats` and `notes` before you trust a count.** A report can be
bounded — a consumer array commonly yields hundreds of thousands of GWAS
associations and the report carries the strongest 1,000 — and those two fields
are where that is stated. A consumer that ignores them will report a truncated
set as though it were complete.

Errors carry a structured body:

```json
{"error": {"code": "unrecognised_format", "title": "...", "message": "...", "hint": "..."},
 "detail": "..."}
```

`code` is the field to branch on. `415` means we could not use the file, `413`
means it needs one of the upload routes above, `503` with a `Retry-After` header
means the analyser is saturated and the request was shed rather than queued —
retry after the stated interval.

## Timing

Reports run synchronously on the instant routes. Large consumer arrays can take
a long time, and the CDN cuts any request off at roughly 100 seconds with a
`524`. If you are submitting whole arrays in bulk, prefer the multipart flow and
the `job_id`, which has no such ceiling.

## Schema

`GET /api/openapi.json` and `GET /api/docs` (Swagger UI) — both key-gated, both
`503` when the API is switched off.

## Operations

`GET /health` is open and reports build commit, queue availability and whether
the JSON API is enabled. `GET /metrics` is key-gated and returns request,
refusal, shed and per-consumer counters. See `docs/OPERATIONS.md`.
