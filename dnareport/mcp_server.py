# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 GoodAncestor
"""MCP server — the report, for someone else's agent.

A finished report is routinely far larger than anything a model can read: a
consumer array yields hundreds of thousands of associations. Handing over the
whole document therefore does not work, and handing over the first N kilobytes of
it is worse, because the cut lands wherever the context ran out. These tools let
an agent ask for the summary first and then query for the findings it actually
wants.

Protocol: MCP 2026-07-28, stateless. There is no session — every request carries
its own protocol version and capabilities, so this mounts inside the existing app
and needs no shared state between calls. Correlation is done the way the spec
recommends for exactly this case: an explicit handle passed as a tool argument.
Ours is the report id from the claim link — a 32-hex UUID4 with a bounded
lifetime, which is what the tools specification asks for of an unauthenticated
server ("generated with sufficient entropy... and given a bounded lifetime").

Authorization is OPTIONAL in this revision and there is nothing to declare when
you have none. The report id IS the capability, exactly as it is for the web
page: someone holding the link can read the report, with their browser or with
their tools, and nothing else can.

The tools read the JSON artefact the worker already published. They never re-run
an analysis — a second run against live sources could disagree with the report
the person is looking at.
"""
from __future__ import annotations
import os
import re
from typing import Any

#: The tool return annotation. `dict` alone is rejected for structured output —
#: the SDK needs a type it can turn into an outputSchema.
ToolResult = dict[str, Any]

#: Reports are addressed by the same id as the claim link, and validated the same
#: way. Without this a tool argument would be a path into the results bucket.
_REPORT_ID = re.compile(r"[0-9a-f]{32}(?:\.[A-Za-z0-9_-]{43})?")

#: Host header values this endpoint answers to. The SDK's DNS-rebinding
#: protection is ON by default and an EMPTY allow-list rejects everything with
#: HTTP 421 — behind Cloudflare the Host is the public name, not localhost, so
#: leaving this unset would mean every request from every agent failed with a
#: status nothing else in this app produces.
MCP_ALLOWED_HOSTS = [h.strip() for h in os.environ.get(
    "DNAREPORT_MCP_ALLOWED_HOSTS",
    "dna.goodancestor.com,localhost,localhost:*,127.0.0.1,127.0.0.1:*").split(",")
    if h.strip()]

MAX_FINDINGS_PER_CALL = int(os.environ.get("DNAREPORT_MCP_PAGE_SIZE", "50"))
DISCLAIMER = (
    "Research associations with evidence tiers, not a diagnosis. "
    "Talk with a clinician before acting."
)


def _bad_id(report_id: str) -> dict | None:
    if not _REPORT_ID.fullmatch(report_id or ""):
        return {"status": "invalid_report_id",
                "detail": "For a private claim, join its job ID and fragment token with a dot. "
                          "Legacy claims use their original 32-character report ID."}
    return None


def _limits_note(doc: dict) -> dict:
    """The truncation state, repeated on EVERY response that returns findings.

    An agent may only ever see one page. If the warning lived solely in the
    summary, a caller that went straight to get_findings — or paginated past the
    first response — would present a bounded set as a complete one, which is the
    failure this whole surface exists to prevent.
    """
    summary = doc.get("summary") or {}
    return {"bounded": bool(summary.get("bounded")),
            "limits": summary.get("limits") or {}}


def summarise(read_report, report_id: str) -> dict:
    """Implementation of the get_report_summary tool (module-level so it can be
    tested without standing up a protocol server)."""
    bad = _bad_id(report_id)
    if bad:
        return bad
    state = read_report(report_id)
    if state.get("status") != "ready":
        return state
    doc = state["report"]
    summary = dict(doc.get("summary") or {})
    summary["report_id"] = report_id
    summary["caveats"] = list(doc.get("notes") or [])
    summary["schema_version"] = doc.get("schema_version")
    return {"status": "ready", "summary": summary}


def _read_ready_report(read_report, report_id: str) -> tuple[dict | None, dict | None]:
    state = read_report(report_id)
    if state is None:
        return None, {"error": "no such report", "disclaimer": DISCLAIMER}
    if state.get("status") == "ready":
        return state.get("report") or {}, None
    if "status" in state:
        return None, state
    return state, None


def _match(finding: dict, *, tier="", gene="", topic="", condition="",
           classification="", direction="", predicted=None,
           risk_allele_carried=None) -> bool:
    detail = finding.get("detail") or {}
    if tier and str(finding.get("tier", "")).lower() != tier.lower():
        return False
    if gene and str(finding.get("gene") or "").upper() != gene.upper():
        return False
    if topic and str(finding.get("topic", "")).lower() != topic.lower():
        return False
    if condition:
        names = [str(name).lower() for name in (detail.get("conditions") or [])]
        interpretation = finding.get("interpretation") or {}
        if interpretation.get("condition"):
            names.append(str(interpretation["condition"]).lower())
        if not any(condition.lower() in name for name in names):
            return False
    significance = str(detail.get("clinical_significance") or "")
    if classification and classification.lower() not in significance.lower():
        return False
    if direction and str(finding.get("direction", "")).lower() != direction.lower():
        return False
    if predicted is not None:
        has_prediction = bool(detail.get("alphamissense") or detail.get("alphagenome"))
        if has_prediction is not predicted:
            return False
    if (risk_allele_carried is not None
            and detail.get("risk_allele_carried") is not risk_allele_carried):
        return False
    return True


def query_findings(read_report, report_id: str, tier: str = "", gene: str = "",
                   topic: str = "", condition: str = "",
                   classification: str = "", direction: str = "",
                   predicted: bool | None = None,
                   risk_allele_carried: bool | None = None,
                   limit: int = MAX_FINDINGS_PER_CALL, offset: int = 0) -> dict:
    """Implementation of the get_findings tool."""
    bad = _bad_id(report_id)
    if bad:
        return bad
    doc, state = _read_ready_report(read_report, report_id)
    if state is not None:
        return state
    rows = [
        finding for finding in doc.get("findings", [])
        if _match(
            finding, tier=tier, gene=gene, topic=topic, condition=condition,
            classification=classification, direction=direction,
            predicted=predicted, risk_allele_carried=risk_allele_carried,
        )
    ]
    rows.sort(key=lambda f: f.get("magnitude") or 0.0, reverse=True)

    total = len(rows)
    offset = max(0, int(offset))
    limit = max(1, min(int(limit), MAX_FINDINGS_PER_CALL))
    page = rows[offset:offset + limit]
    return {"status": "ready", "report_id": report_id,
            "total_matching": total, "n_matching": total,
            "offset": offset, "returned": len(page),
            "more": offset + len(page) < total,
            **_limits_note(doc),
            "findings": page, "disclaimer": DISCLAIMER}


def important_findings(read_report, report_id: str) -> dict:
    """Return the findings placed first by report promotion rules."""
    bad = _bad_id(report_id)
    if bad:
        return bad
    doc, state = _read_ready_report(read_report, report_id)
    if state is not None:
        return state
    return {
        "status": "ready", "report_id": report_id,
        "findings": list(doc.get("important") or []),
        "disclaimer": DISCLAIMER, **_limits_note(doc),
    }


def one_finding(read_report, report_id: str, marker: str) -> dict:
    """Return one finding by its marker id."""
    bad = _bad_id(report_id)
    if bad:
        return bad
    doc, state = _read_ready_report(read_report, report_id)
    if state is not None:
        return state
    for finding in doc.get("findings", []):
        if str(finding.get("marker", "")).lower() == marker.lower():
            return {
                "status": "ready", "report_id": report_id,
                "finding": finding, "disclaimer": DISCLAIMER,
                **_limits_note(doc),
            }
    return {
        "error": f"no finding for marker {marker}", "disclaimer": DISCLAIMER,
    }


def _outcomes_response(read_report, report_id: str) -> dict:
    bad = _bad_id(report_id)
    if bad:
        return bad
    doc, state = _read_ready_report(read_report, report_id)
    if state is not None:
        return state
    return {
        "status": "ready",
        "report_id": report_id,
        "outcomes": list(doc.get("outcomes") or []),
        "disclaimer": DISCLAIMER,
        **_limits_note(doc),
    }


def get_outcomes(read_report, report_id: str) -> dict:
    """Return the report's findings grouped by outcome."""
    return _outcomes_response(read_report, report_id)


def _actions_response(read_report, report_id: str) -> dict:
    bad = _bad_id(report_id)
    if bad:
        return bad
    doc, state = _read_ready_report(read_report, report_id)
    if state is not None:
        return state
    return {
        "status": "ready",
        "report_id": report_id,
        "actions": list(doc.get("actions") or []),
        "disclaimer": DISCLAIMER,
        **_limits_note(doc),
    }


def get_actions(read_report, report_id: str) -> dict:
    """Return actions that have one of the approved published bases."""
    return _actions_response(read_report, report_id)


def build_mcp(read_report):
    """Construct the MCP server. `read_report(report_id)` returns either
    {"status": "ready", "report": <the published JSON>} or a status dict
    explaining why there is nothing to read yet.

    Returns None when the mcp package is not installed, so the app runs without
    it rather than failing to import.
    """
    try:
        from mcp.server import MCPServer
    except ImportError:
        return None

    mcp = MCPServer("DNA-Report")

    # structured_output: the result travels as `structuredContent` against a
    # declared outputSchema, not only as JSON serialised into a text block. A
    # consumer that has to json.loads a string out of prose is back to scraping,
    # which is the thing this surface exists to replace. The SDK still emits the
    # text form alongside it for older clients.
    @mcp.tool(structured_output=True)
    def get_report_summary(report_id: str) -> ToolResult:
        """Summarise a finished DNA-Report: how many findings, of what strength,
        which reference databases were consulted, the strongest findings, and
        whether the report is a complete account or a truncated one.

        Call this before get_findings. A report can contain hundreds of thousands
        of findings, and this is the only response guaranteed to fit in context.
        """
        return summarise(read_report, report_id)

    @mcp.tool(structured_output=True)
    def get_findings(report_id: str, tier: str = "", gene: str = "",
                     topic: str = "", condition: str = "",
                     classification: str = "", direction: str = "",
                     predicted: bool | None = None,
                     risk_allele_carried: bool | None = None,
                     limit: int = MAX_FINDINGS_PER_CALL,
                     offset: int = 0) -> ToolResult:
        """Query the findings in a finished DNA-Report.

        Filter research associations by evidence, gene, topic, condition,
        classification, direction, prediction, or carried risk allele.

        Results include `interpretation.next_step` when the report provides it.
        """
        return query_findings(read_report, report_id, tier=tier, gene=gene,
                              topic=topic, condition=condition,
                              classification=classification, direction=direction,
                              predicted=predicted,
                              risk_allele_carried=risk_allele_carried,
                              limit=limit, offset=offset)

    @mcp.tool(structured_output=True)
    def get_important_findings(report_id: str) -> ToolResult:
        """Return research findings that the report places first.

        Each result states its promotion reason and includes the next step.
        """
        return important_findings(read_report, report_id)

    @mcp.tool(structured_output=True)
    def get_finding(report_id: str, marker: str) -> ToolResult:
        """Return one research finding by marker.

        The result includes its interpretation and evidence chain.
        """
        return one_finding(read_report, report_id, marker)

    @mcp.tool(structured_output=True)
    def get_outcomes(report_id: str) -> ToolResult:
        """Return findings grouped by condition, medicine, trait, or age."""
        return _outcomes_response(read_report, report_id)

    @mcp.tool(structured_output=True)
    def get_actions(report_id: str) -> ToolResult:
        """Return actions backed by ClinGen, CPIC, ACMG, or smoking evidence."""
        return _actions_response(read_report, report_id)

    return mcp


def mcp_app(mcp):
    """The ASGI app to mount, configured for this deployment.

    stateless_http because the protocol is stateless in this revision and there is
    no reason for an instance to hold anything between calls. json_response
    because nothing here streams — every tool returns a whole answer.

    NOTE the endpoint is `/mcp/`, with the slash. Mounted at /mcp, a request to
    `/mcp` is answered 307 by the PARENT router before this app is reached, so it
    cannot be handled here. 307 preserves method and body and every client tested
    follows it, but the slashed form is the one to publish.
    """
    from mcp.server.transport_security import TransportSecuritySettings
    return mcp.streamable_http_app(
        # The sub-app serves "/mcp" of its OWN path space by default, so mounting
        # it under /mcp puts the endpoint at /mcp/mcp and everything else 404s.
        # Serving its root means the mount point IS the endpoint.
        streamable_http_path="/",
        json_response=True,
        stateless_http=True,
        transport_security=TransportSecuritySettings(
            allowed_hosts=MCP_ALLOWED_HOSTS,
            allowed_origins=MCP_ALLOWED_HOSTS),
    )
