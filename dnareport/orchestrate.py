# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 GoodAncestor
"""Orchestrator — one upload in, one merged evidence-tiered report out.

DNA-Report is the thin product layer above the engines. It owns no analysis and
no databases: it detects the file type, routes to MethylAsk (methylation) and/or
GeneAsk (variants), collects the bio-core Finding objects each returns, and hands
the merged set to bio-core's renderer. An ONT modBAM routes to BOTH — bio-core
splits it into a methylation stream and a variant stream first.

Dependency direction (acyclic): DNA-Report -> {MethylAsk, GeneAsk} -> bio-core.
"""
from __future__ import annotations
import contextlib
import gzip
import os
import shutil
import tempfile
from dataclasses import dataclass, field
from .detect import detect, InputKind, ROUTING

# Ceiling on GWAS trait associations carried into one report. Consumer arrays are
# selected for GWAS overlap, so this is the difference between a readable report
# and a half-gigabyte document — see cap_gwas_findings().
MAX_GWAS_FINDINGS = int(os.environ.get("DNAREPORT_MAX_GWAS_FINDINGS", "1000"))


def cap_gwas_findings(gwas: list, limit: int = None):
    """(kept, notes) — the strongest `limit` associations, and a note if any were
    dropped.

    A 650k-variant AncestryDNA export measured 442,719 GWAS findings and rendered
    a 495 MB report: not readable, and on a slow connection not downloadable.

    Two properties matter. Ranking is by p-value so truncation keeps the best
    evidence rather than whatever the file listed first — and an association with
    NO p-value sorts last, because ranking an unquantified claim above a
    genome-wide significant one would put the least supported result at the top.
    And the cut is stated in the report, because silent truncation reads as "this
    is everything we found".
    """
    limit = MAX_GWAS_FINDINGS if limit is None else limit
    if len(gwas) <= limit:
        return gwas, []
    gwas = sorted(gwas, key=lambda f: (f.detail or {}).get("p") or 1.0)
    total = len(gwas)
    return gwas[:limit], [
        f"GWAS Catalog: showing the {limit} most statistically significant "
        f"associations of {total} found. The rest are weaker associations on the "
        "same array, omitted to keep the report readable rather than because "
        "they were judged unreliable."]


@dataclass
class ReportResult:
    kind: InputKind
    engines: tuple
    findings: list = field(default_factory=list)
    provider_status: list = field(default_factory=list)
    notes: list = field(default_factory=list)
    clocks: list = field(default_factory=list)   # list[ClockResult] from the aging engine
    tissue: str | None = None                     # sample tissue used for clock validity
    scan_stats: dict = field(default_factory=dict)  # metrics about what was scanned
    read_first: list = field(default_factory=list)  # promoted findings, display order
    age: float | None = None
    sex: str | None = None
    age_source: str | None = None
    sex_source: str | None = None
    trait_scores: list = field(default_factory=list)
    outcomes: list = field(default_factory=list)
    actions: list = field(default_factory=list)


def _attach_sample_readings(findings: list, betas: dict):
    """Put the reader's own value on each finding about one of their probes.

    A finding that says a site is associated with lower methylation, without ever
    showing what this person's methylation was, is a fact about a cohort rather
    than about them. The reference highlight cards are skipped — they already plot
    the reading on their own scale, so annotating them would state it twice.

    Only `detail` is set, never the description: bio-core groups findings into one
    card per marker, so the renderer shows this once in the card header. Writing
    it into each description restated the same number up to 30 times per card.
    """
    for f in findings:
        if f.source == "marker_reference":
            continue
        v = betas.get(f.marker)
        if v is None:
            continue
        f.detail = {**(f.detail or {}), "your reading": round(float(v), 3)}
    return findings


def _reference_findings(betas: dict, tissue: str | None = None):
    """Position a beta profile against MethylAsk's curated reference values.

    These are absolute population levels quoted from named publications, so the
    report can say "your value is X; never-smokers median Y [PMID]" rather than
    leaving a bare number. Local arithmetic, so it runs on the FULL profile —
    unlike the provider annotation above, which is capped because it is one
    network lookup per marker.

    A reference measured in a tissue this sample is not is reported as
    unavailable (Tier.UNKNOWN) with the reason, never rendered as a comparison:
    at cg05575921 the pediatric buccal demo would otherwise land nearest the
    whole-blood current-smoker median.
    """
    from biocore.providers.base import Finding, Tier, Category
    from methylask.reference import (positions_for_sample, load_reference_table,
                                     marker_meaning, reference_for)

    table = load_reference_table()
    findings = []
    for mp in positions_for_sample(betas, tissue=tissue, table=table):
        meaning = marker_meaning(table, mp.probe)
        base = {"beta": mp.sample_beta, **meaning}

        if mp.suppressed_reason:
            ref_tissues = sorted({r.get("tissue", "") for r in reference_for(table, mp.probe)
                                  if r.get("tissue")})
            findings.append(Finding(
                marker=mp.probe, source="marker_reference",
                description=(f"No comparison shown for a {tissue} sample — published "
                             f"values are {', '.join(ref_tissues)} only."
                             if tissue and ref_tissues else
                             f"No comparison shown: {mp.suppressed_reason}."),
                tier=Tier.UNKNOWN, categories=[Category.AGING],
                detail={**base, "reference_withheld": True,
                        "reference_tissue": ", ".join(ref_tissues) or None,
                        "suppressed_reason": mp.suppressed_reason}))
            continue

        groups = [{"group": p.reference_group, "beta": p.reference_beta,
                   "stat": p.stat, "n": p.n, "tissue": p.tissue, "pmid": p.pmid}
                  for p in mp.positions]
        nearest = min(mp.positions, key=lambda p: abs(p.delta))
        findings.append(Finding(
            marker=mp.probe, source="marker_reference",
            description=(f"Closest published group: {nearest.reference_group}."),
            tier=Tier.MODERATE, categories=[Category.AGING],
            detail={**base, "groups": groups,
                    "reference_tissue": nearest.tissue,
                    "reference_n": nearest.n,
                    "nearest_group": nearest.reference_group},
            pmids=sorted({p.pmid for p in mp.positions if p.pmid})))
    return findings


def _run_methylask(path: str, kind: InputKind, *, tissue: str | None = None,
                   age: float | None = None,
                   max_markers: int | None = 40, notes: list | None = None,
                   scan_stats: dict | None = None, person_context: dict | None = None,
                   nanopore_sample=None):
    """Call the MethylAsk engine -> (findings, provider_status, clocks). Import
    lazily so DNA-Report can run with only one engine installed.

    Runs the epigenetic clocks on the full beta profile (passing `tissue` so
    blood-trained clocks on a non-blood sample are flagged, not trusted), and
    annotates a capped set of markers via the providers (annotation is one live
    lookup per marker, so it is capped to keep the request path light — heavy
    full-array runs go through the queue tier)."""
    from biocore.providers.registry import Registry
    from methylask.providers.ewas_catalog import EwasCatalogProvider
    from methylask.providers.clinvar import ClinVarProvider
    from methylask.providers.gdc import GdcProvider
    from methylask.ingest.beta_matrix import read_beta_matrix
    from methylask import clocks as _clocks

    reg = Registry()
    provider_options = {"offline_only": True} if nanopore_sample is not None else {}
    for p in (EwasCatalogProvider(**provider_options), ClinVarProvider(**provider_options),
              GdcProvider(**provider_options)):
        reg.register(p)

    from methylask.normalize import base_probe

    clock_results = []
    markers = []
    base_betas: dict = {}
    if nanopore_sample is not None:
        # Native read fractions locate research associations. Array-derived
        # clocks and population comparisons require separate platform validation.
        base_betas = dict(nanopore_sample.betas)
        markers = list(nanopore_sample.markers)
    elif kind == InputKind.BETA_MATRIX:
        sample = read_beta_matrix(path)
        markers = sample.markers                      # list[str] of probe ids
        # Clocks are keyed by BASE probe id. EPICv2 exports carry replicate
        # suffixes (cg#####_TC21); without stripping them every clock resolves
        # zero CpGs and the report silently shows no age.
        base_betas = {base_probe(k): v for k, v in sample.betas.items()}
        if person_context is not None:
            person_context["betas"] = base_betas
        # clocks run on the WHOLE profile (cheap arithmetic, no network)
        # MethylAsk gains the age parameter in Lane S3. Keep this commit usable
        # with the preceding engine revision while still passing age as soon as
        # that interface exists.
        import inspect
        clock_kwargs = {"tissue": tissue}
        if "age" in inspect.signature(_clocks.run_all).parameters:
            clock_kwargs["age"] = age
        clock_results = _clocks.run_all(base_betas, **clock_kwargs)

    notes = notes if notes is not None else []
    scan_stats = scan_stats if scan_stats is not None else {}
    scan_stats["markers_scanned"] = len(markers)
    if max_markers and len(markers) > max_markers:
        notes.append(
            f"Methylation annotation covers the first {max_markers} of "
            f"{len(markers)} markers."
        )
        scan_stats.setdefault("limits", {})["methylation_markers"] = {
            "shown": max_markers, "found": len(markers),
        }
    capped = markers[:max_markers] if (max_markers and markers) else markers
    rep = reg.annotate(capped) if capped else reg.annotate([])
    findings = _attach_sample_readings(rep.all_findings(), base_betas)

    # Curated reference context: local, so it sees the whole profile rather than
    # the capped subset. Keyed by base probe id (EPICv2 carries replicate suffixes).
    if kind == InputKind.BETA_MATRIX and base_betas:
        findings += _reference_findings(base_betas, tissue=tissue)

    return findings, rep.provider_status, clock_results


def _reader_error(e: Exception) -> str:
    """A one-line, plain-English reason a variant reader refused a file.

    These strings reach the reader in the report's notes, so they name the file
    problem rather than the Python exception where the two differ.
    """
    msg = str(e).strip() or e.__class__.__name__
    if isinstance(e, NotImplementedError) and "seek" in msg:
        # htslib can only seek in BGZF; a .vcf.gz made with plain gzip raises this
        return ("the file is compressed with plain gzip rather than bgzip, which "
                "the variant reader cannot index. Re-compress with `bgzip`, or "
                "upload the VCF uncompressed.")
    return f"{e.__class__.__name__}: {msg[:200]}"


def _is_bgzf(path: str) -> bool:
    """True if a gzip file is BGZF (block-gzip), the only flavour htslib reads.

    BGZF is gzip with an extra 'BC' subfield in the header, so the distinction is
    invisible from the filename: `gzip file.vcf` and `bgzip file.vcf` both produce
    `file.vcf.gz`, and only the second one can be read by pysam.
    """
    try:
        with open(path, "rb") as fh:
            head = fh.read(16)
    except OSError:
        return False
    return head[:4] == b"\x1f\x8b\x08\x04" and head[12:14] == b"BC"


@contextlib.contextmanager
def _pysam_readable(path: str, kind: InputKind, result: "ReportResult"):
    """Yield a path the variant readers can actually open.

    A VCF compressed with plain gzip instead of bgzip is a routine thing for a
    user to produce — the extension is identical — and htslib cannot read it:
    every variant reader raises, and the report comes back empty. Decompressing
    to scratch costs one pass over the file and turns a dead end into a report.

    Only the VCF path needs this; the methylation formats are not read via htslib,
    and decompressing a large beta matrix here would be waste.
    """
    if kind != InputKind.VCF or not str(path).endswith(".gz") or _is_bgzf(path):
        yield path
        return
    tmp = tempfile.mkdtemp(prefix="dnr-gz-")
    plain = os.path.join(tmp, os.path.basename(path)[: -len(".gz")])
    try:
        with gzip.open(path, "rb") as src, open(plain, "wb") as dst:
            from .uploads import bounded_copy, MAX_EXPANDED_BYTES
            bounded_copy(src, dst, MAX_EXPANDED_BYTES)
        result.notes.append(
            "This VCF was compressed with plain gzip rather than bgzip, so it was "
            "decompressed before analysis. The results are unaffected; bgzip is "
            "faster to read if you upload again.")
        yield plain
    except OSError as e:
        result.notes.append(f"This VCF could not be decompressed: {_reader_error(e)}")
        yield path
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _run_geneask(path: str, kind: InputKind, trait_table: str | None = None,
                 *, scan_stats: dict | None = None, statuses: list | None = None,
                 person_context: dict | None = None, offline_only: bool = False,
                 allow_diplotypes: bool = True):
    """Interpret a single-sample VCF/23andMe callset -> (findings, status).

    Two screens: the ClinVar clinical panel (pathogenic/likely-pathogenic hits,
    incl. cancer-predisposition genes) always runs; the trait table runs when
    supplied. Every finding is tagged modality='genome' so the report's source
    bubble/filter mark it as genome-derived (vs methylome).
    """
    findings = []
    notes: list[str] = []
    scan_stats = scan_stats if scan_stats is not None else {}
    statuses = statuses if statuses is not None else []
    limits: dict[str, dict] = {}     # what was capped, as data — see the GWAS cut
    is_array = kind in (InputKind.ARRAY_GENOTYPE, InputKind.TWENTYTHREE_AND_ME)

    # array formats have no REF/ALT and vary in genome build, so parse once and
    # reuse the parsed callset for both the ClinVar screen and the trait table.
    carried = []
    parsed = None
    if is_array:
        try:
            from geneask.parsers import parse_file
            parsed = parse_file(path)
        except ImportError:
            raise
        except Exception as e:
            # Everything downstream of the parse is gated on `parsed`, so losing
            # this exception silently produced a report with no findings and no
            # stated reason — for a consumer genotype export, which is the most
            # common upload there is. Say it instead.
            parsed = None
            notes.append("This genotype export could not be parsed, so no variant "
                         f"screen ran on it: {_reader_error(e)}")
    if is_array and parsed is not None and not getattr(parsed, "records", None):
        notes.append("This genotype export parsed but contained no genotype rows, "
                     "so there was nothing to screen. A partial or re-saved export "
                     "is the usual cause — upload the file exactly as downloaded.")
    if parsed is not None:
        scan_stats["markers_scanned"] = len(getattr(parsed, "records", None) or [])
        if person_context is not None:
            calls = []
            for record in parsed.records:
                if record.is_nocall:
                    continue
                if not record.allele2:
                    zygosity = "hemi"
                elif record.allele1 == record.allele2:
                    zygosity = "hom"
                else:
                    zygosity = "het"
                calls.append({"chrom": record.chrom, "zygosity": zygosity})
            person_context["calls"] = calls

    # ClinVar clinical screen. Two input paths:
    #   VCF        -> bio-core carried_variants (pysam, REF/ALT already in the file)
    #   array data -> parser registry -> panel-anchored carried variants, with
    #                 GRCh37->38 liftover so build-37 uploads still match the
    #                 GRCh38 panel (otherwise they silently match nothing)
    try:
        from geneask.interpret.clinvar_screen import screen_findings, load_panel
        panel = load_panel()
        from biocore.providers.base import Health, ProviderStatus
        panel_count = sum(len(entry.get("variants", [])) for entry in panel.values())
        statuses.append(ProviderStatus(
            name="clinvar_panel_157", health=Health.OK,
            version="bundled", record_count=panel_count,
            note="The bundled ClinVar panel was used.",
        ))
        if is_array:
            if parsed is not None:
                from geneask.parsers.to_carried import carried_from_parse
                carried = carried_from_parse(parsed, panel)   # appends build note to parsed.notes
                findings += screen_findings(carried, panel)
        else:
            from biocore.variants.carried import carried_variants
            carried = carried_variants(path)
            if person_context is not None:
                person_context["calls"] = carried
            scan_stats["markers_scanned"] = len(carried)
            if not carried:
                notes.append(
                    "No carried variants were read from this VCF, so the ClinVar "
                    "screen had nothing to match. The usual cause is a sites-only "
                    "VCF: with no sample column there are no genotypes, and a "
                    "variant list without genotypes says nothing about the person "
                    "who uploaded it.")
            findings += screen_findings(carried, panel)
    except ImportError:
        raise
    except Exception as e:
        # A malformed file or missing pysam shouldn't kill the whole report — but
        # it MUST NOT vanish either. Swallowed silently, an unreadable VCF came
        # back as a scan that legitimately found nothing, which is a different
        # claim entirely and one the reader has no way to question.
        notes.append("ClinVar screen did not run on this file: "
                     f"{_reader_error(e)}")

    # trait table: fall back to GeneAsk's bundled consumer-genetics table when a
    # caller doesn't supply one, so a genome upload reports traits by default.
    try:
        from geneask.interpret.traits import (trait_findings,
            trait_findings_from_parse, DEFAULT_TRAIT_TABLE)
        table = trait_table or DEFAULT_TRAIT_TABLE
        if is_array:
            tf = trait_findings_from_parse(parsed, table) if parsed is not None else []
        else:
            tf = trait_findings(path, table)
        for f in tf:
            if f.detail is None:
                f.detail = {}
            # traits are behavioural/physiological, not clinical -> topic 'trait'
            f.detail.setdefault("topic", "other")
        findings += tf
    except Exception as e:
        notes.append(f"Trait table did not run on this file: {_reader_error(e)}")

    # GWAS Catalog SNP-trait annotations, mirror-first: only fires when the
    # GWAS mirror volume has been built (refresh:gwas on a worker). For array
    # uploads we have the carried rsIDs + alleles directly; a bare mirror-miss
    # returns nothing, so this is a no-op until the mirror exists.
    try:
        if is_array and parsed is not None:
            from geneask.annotators.gwas_catalog import (mirror_lookup_many,
                                                         findings_from_rows)
            # Fetch every association for the whole callset up front. Asking per
            # record opened one SQLite connection per SNP — measured at 31s of a
            # 48s report on a 650k-variant consumer array, two thirds of the
            # runtime, and the reason a large array outran the CDN's 100s ceiling.
            # The rsIDs are deduplicated on the way in; a callset repeats them.
            usable = [r for r in parsed.records
                      if not r.is_nocall and r.rsid.startswith("rs")]
            by_rsid = mirror_lookup_many(r.rsid for r in usable)
            seen = 0
            gwas: list = []
            for r in usable:
                rows = by_rsid.get(r.rsid)
                if not rows:
                    continue
                carried = {a for a in (r.allele1, r.allele2) if a}
                gfs = findings_from_rows(r.rsid, rows, carried_alleles=carried)
                gwas += gfs
                seen += 1 if gfs else 0
            # Bound the report. Nothing is filtered on scientific grounds here;
            # it is a size limit, and it says so in the report.
            # NOT capped here. The cut is a limit on what one HTML DOCUMENT can
            # usefully hold, not a judgement about the science, so it belongs to
            # rendering — see report._render_findings. Capping during analysis put
            # the truncation into every output at once, including the JSON an agent
            # reads and the archive a person downloads, which is the wrong place to
            # decide someone cannot have their own results. Compression is what
            # made keeping them affordable: a complete set is ~9 MB gzipped where
            # raw it was ~178 MB.
            findings += gwas
            if seen:
                notes.append(f"GWAS Catalog: annotated {seen} variants from the local mirror")
    except Exception:
        pass

    # CPIC pharmacogenomics: sequencing inputs enter PharmCAT once, then CPIC
    # guidance is selected by the resulting phenotype. Arrays retain gene-level
    # guidance because their sparse sites do not support diplotype calling.
    try:
        from geneask.annotators import cpic_pgx, pharmcat

        def add_gene_guidance() -> None:
            genes = {str((f.detail or {}).get("gene")) for f in findings
                     if (f.detail or {}).get("gene")}
            seen_genes = set()
            for gene in sorted(genes):
                by_drug = {}
                for recommendation in cpic_pgx.recommendations_for_gene(gene):
                    by_drug.setdefault(recommendation.detail["drug"], recommendation)
                for recommendation in by_drug.values():
                    findings.append(recommendation)
                    seen_genes.add(gene)
            if seen_genes:
                notes.append(
                    f"CPIC provides drug guidance for {len(seen_genes)} gene(s) with variants."
                )

        platform = "ARRAY" if is_array or not allow_diplotypes else "WGS"
        if not pharmcat.platform_ok(platform):
            notes.append(
                "Pharmacogenomic guidance is by gene only: this file type does not "
                "support diplotype calling."
            )
            add_gene_guidance()
        elif not pharmcat.available():
            notes.append(
                "Pharmacogenomic guidance is by gene only: PharmCAT is not installed "
                "on this worker."
            )
            add_gene_guidance()
        else:
            with tempfile.TemporaryDirectory(prefix="pharmcat-") as scratch:
                calls = pharmcat.call_diplotypes(path, scratch)
            if getattr(calls, "note", None):
                notes.append(calls.note)
            seen_phenotypes = set()
            seen_drugs = set()
            for gene, call in sorted(calls.items()):
                phenotype = str(call.get("phenotype") or "").strip()
                if not phenotype:
                    continue
                recommendations = cpic_pgx.recommendations_for_phenotype(
                    gene,
                    phenotype,
                    diplotype=call.get("diplotype"),
                    activity_score=call.get("activity_score"),
                    diplotype_source=call.get("source"),
                )
                for recommendation in recommendations:
                    drug_key = (gene, recommendation.detail.get("drug"))
                    if drug_key in seen_drugs:
                        continue
                    seen_drugs.add(drug_key)
                    findings.append(recommendation)
                    seen_phenotypes.add((gene, phenotype))
            if seen_phenotypes:
                notes.append(
                    f"CPIC selects drug guidance for {len(seen_phenotypes)} PharmCAT phenotype(s)."
                )
    except Exception:
        pass

    # Predictions retain their own coverage and never change clinical tiers.
    from .predictions import enrich, provider_statuses, select_novel_candidates, declared_grch38
    # Array screen markers are anchored to the GRCh38 panel; VCF markers need
    # an explicit assembly declaration before coordinate-only Atlas lookup.
    atlas_grch38 = is_array
    if not is_array:
        try:
            atlas_grch38 = declared_grch38(path)
        except (OSError, ValueError):
            atlas_grch38 = False
    if atlas_grch38:
        for finding in findings:
            finding.detail['reference_build'] = 'GRCh38'
    novel = []
    selection = {"status": "not_applicable", "selected": 0}
    if not is_array and not offline_only:
        try:
            novel, selection = select_novel_candidates(carried, findings, path)
        except Exception:
            selection = {"status": "unavailable", "selected": 0}
    prediction_status = enrich(findings + novel, offline=offline_only)
    prediction_status["selection"] = selection
    findings += [f for f in novel if f.detail.get("alphagenome") or f.detail.get("alphamissense")
                 or (f.detail.get("alphagenome_atlas") or {}).get("avi_score") is not None
                 or (f.detail.get("alphagenome_atlas") or {}).get("tracks")]
    for f in novel:
        f.detail["variant_explorer_url"] = "/explore?variant=" + f.marker
    if selection.get("not_screened", 0):
        limits["ai_candidates"] = {"shown": selection.get("screened", 0),
                                   "found": selection["quality_eligible"],
                                   "scope": "quality-qualified candidate screen, not model positives"}
    scan_stats["ai_predictions"] = prediction_status
    statuses.extend(provider_statuses(prediction_status))
    for model, label in (("alphamissense", "AlphaMissense"), ("alphagenome", "AlphaGenome"),
                         ("alphagenome_atlas", "AlphaGenome Atlas")):
        row = prediction_status[model]
        notes.append(f"{label}: {row.get('status', 'not run')}; {row.get('scored', 0)} variants scored.")
    if selection.get("quality_eligible"):
        notes.append(f"Additional-variant research screen: examined {selection.get('screened', 0)} of "
                     f"{selection['quality_eligible']} quality-qualified candidates; "
                     f"{selection.get('selected', 0)} were uncertain or lacked an exact local ClinVar match. "
                     f"Selection: {selection.get('selection', 'call quality')}. AVI ranks predicted molecular impact, not disease risk.")
    if offline_only:
        notes.append("Variant annotations used local reference data only; live per-variant APIs were not queried.")
        for finding in findings:
            finding.detail = {**(finding.detail or {}), "modality": "genome"}
        return findings, notes, limits

    # gnomAD population frequency, layered onto variant findings (chrom-pos-ref-alt
    # markers): reframes a scary ClinVar hit with how common the variant actually is.
    # Per-variant + disk-cached, so it's a bounded number of lookups, no mirror.
    try:
        from geneask.annotators.gnomad_freq import (annotate_findings as _gnomad,
                                                    default_budget as _gnomad_budget)
        # Paced, not capped: gnomAD publishes 30 requests/minute per IP and no
        # daily quota, so a report may make as many lookups as it needs at that
        # rate. What is bounded is how long ONE report waits for it — a latency
        # decision. Either way, say so in the notes when lookups were skipped: a
        # silently truncated enrichment reads as "this variant isn't in gnomAD",
        # which is a different and stronger claim than "we didn't look".
        budget = _gnomad_budget()
        got = _gnomad(findings, budget=budget)
        if got:
            notes.append(f"gnomAD: added population frequency to {got} variant findings")
        if budget.halted:
            notes.append("gnomAD: rate-limited by the API; some frequencies were not looked up")
        elif budget.deadline is not None and budget.deadline.expired():
            notes.append(f"gnomAD: made {budget.spent} lookups within this report's time "
                         "budget; uncached variants were left un-annotated")
    except Exception:
        pass

    # tag provenance so the renderer's modality bubble/filter light up
    for f in findings:
        if f.detail is None:
            f.detail = {}
        f.detail.setdefault("modality", "genome")
    # surface build/liftover handling to the report (parsed.notes set by the converter)
    if parsed is not None:
        notes += parsed.notes
    return findings, notes, limits


def compare(vcf: str) -> ReportResult:
    """Reconcile multiple tests of one person from a merged multi-sample VCF.

    Each sample column is one test (e.g. several 23andMe chips + a WGS). Drives
    GeneAsk's compare (which rests on bio-core.compare): pairwise concordance,
    discordance typing, and a KING self-identity check (are all samples really
    the same person?). Returns a ReportResult whose findings are the identity
    check + cross-test concordance, renderable through the same bio-core renderer
    as analyze().
    """
    result = ReportResult(kind=InputKind.VCF, engines=("geneask.compare",))
    try:
        from geneask.compare import compare_findings
        result.findings += compare_findings(vcf)
        if not result.findings:
            result.notes.append("Comparison produced no findings — check the VCF "
                                 "has >=2 sample columns.")
    except ImportError as e:
        result.notes.append(f"GeneAsk not installed: {e}")
    return result


def analyze(path: str, *, trait_table: str | None = None,
            reference_fasta: str | None = None,
            tissue: str | None = None,
            age: float | None = None,
            sex: str | None = None,
            nanopore_config=None, sample_id: str | None = None,
            reference_build: str | None = None, min_coverage: int = 5,
            nanopore_vcf: str | None = None, combined_strands: bool = False) -> ReportResult:
    """Detect, route, run engine(s), collect merged findings.

    reference_fasta: optional override for the locally configured GRCh38 FASTA.
    Native input also requires reference/model/tool configuration; direct
    bedMethyl requires an explicit reference_build declaration.
    tissue: sample tissue (e.g. 'blood','saliva','buccal'); passed to the clock
    engine so a clock trained on a different tissue is flagged, not trusted.
    """
    kind = detect(path)
    engines = ROUTING[kind]
    result = ReportResult(
        kind=kind,
        engines=engines,
        tissue=tissue,
        age=age,
        sex=sex,
        age_source="user" if age is not None else None,
        sex_source="user" if sex is not None else None,
    )

    if kind == InputKind.UNKNOWN:
        result.notes.append(f"Could not determine file type for {path}; no engine routed.")
        return result

    if kind in (InputKind.MODBAM, InputKind.POD5, InputKind.BEDMETHYL):
        from .nanopore_report import analyze_native
        return analyze_native(
            path, result, config=nanopore_config, reference_fasta=reference_fasta,
            reference_build=reference_build, sample_id=sample_id,
            min_coverage=min_coverage, vcf_path=nanopore_vcf,
            combined_strands=combined_strands, trait_table=trait_table,
        )

    # engines read `work`, which is `path` except for a plain-gzip VCF; scan_stats
    # keeps `path` so the report states the size of what the user actually uploaded.
    limits: dict[str, dict] = {}
    methyl_context: dict = {}
    genome_context: dict = {}
    with _pysam_readable(path, kind, result) as work:
        if "methylask" in engines:
            try:
                f, st, clk = _run_methylask(
                    work, kind, tissue=tissue, age=age, notes=result.notes,
                    scan_stats=result.scan_stats, person_context=methyl_context,
                )
                result.findings += f
                result.provider_status += st
                result.clocks += clk
            except ImportError as e:
                result.notes.append(f"MethylAsk not installed: {e}")

        if "geneask" in engines:
            try:
                f, gnotes, glimits = _run_geneask(
                    work, kind, trait_table=trait_table,
                    scan_stats=result.scan_stats, statuses=result.provider_status,
                    person_context=genome_context,
                )
                result.findings += f
                result.notes += gnotes
                limits.update(glimits)
            except ImportError as e:
                result.notes.append(f"GeneAsk not installed: {e}")

    try:
        from methylask.aggregate import aggregate_by_trait
        result.findings = aggregate_by_trait(result.findings, tissue)
    except ImportError:
        pass
    finish(result)
    _apply_guesses(
        result,
        genome_calls=genome_context.get("calls") or [],
        methyl_betas=methyl_context.get("betas") or {},
    )
    prior_limits = dict(result.scan_stats.get("limits") or {})
    result.scan_stats = _scan_stats(path, result)
    result.scan_stats["limits"] = {**prior_limits, **limits}
    return result


def _apply_guesses(result: "ReportResult", *, genome_calls: list, methyl_betas: dict) -> None:
    from .guess import guess_age, guess_sex_genome, guess_sex_methylome

    if result.age is None:
        age = guess_age(result.clocks)
        if age is not None:
            result.age = age
            result.age_source = "guess"
    if result.sex is None:
        sex = guess_sex_genome(genome_calls) or guess_sex_methylome(methyl_betas)
        if sex is not None:
            result.sex = sex
            result.sex_source = "guess"


def finish(result: "ReportResult") -> "ReportResult":
    """Interpret, promote, group and plan, in that order. Every path that builds
    a result — analysis, and the demo that merges two — runs this once, so the
    views and exports never disagree about what was promoted."""
    _interpret_and_promote(result)
    try:
        from geneask.interpret.polygenic import trait_scores
        result.trait_scores = trait_scores(result.findings)
    except ImportError:
        pass
    from .action_plan import build_actions
    from .outcomes import build_outcomes
    result.actions = build_actions(result)
    result.outcomes = build_outcomes(result)
    return result


def _interpret_and_promote(result: "ReportResult") -> None:
    """Fill each finding's meaning, then decide what to read first. Runs once,
    here, so every path (inline, worker, CLI) and every format sees the same
    interpretation and the same promoted set."""
    try:
        from geneask.interpret.meaning import interpret as _interp_genome
        _interp_genome(result.findings)
    except ImportError:
        pass
    try:
        from methylask.meaning import interpret as _interp_methyl
        _interp_methyl(result.findings)
    except ImportError:
        pass
    from .triage import promote
    result.read_first = promote(result.findings)


# reference-corpus sizes (approx, measured) each source represents — so the report
# can say "N million variants of science scanned", investing the user in the scale.
_CORPUS_SCALE = {
    "clinvar": 4_200_000, "gwas_catalog": 1_000_000, "alphamissense": 71_000_000,
    "gnomad": 800_000_000, "cpic": 5_000, "ewas_catalog": 8_000_000,
    "gdc": 480_000, "alphagenome": 0,
}


def _scan_stats(path: str, result: "ReportResult") -> dict:
    """Metrics derived from the providers and markers this scan used."""
    import os
    from biocore.report.sources import resolve as _rsrc
    findings = result.findings
    # classified vs uncertain (a finding is 'uncertain' if its tier is speculative/
    # unknown or its ClinVar significance is uncertain/conflicting)
    def _uncertain(f):
        sig = str((f.detail or {}).get("clinical_significance", "")).lower()
        t = getattr(f.tier, "value", str(f.tier))
        return ("uncertain" in sig or "conflicting" in sig or t in ("speculative", "unknown"))
    classified = sum(1 for f in findings if not _uncertain(f))
    uncertain = len(findings) - classified
    # Distinct finding sources remain useful when no provider status is available.
    srcs = {}
    for f in findings:
        s = _rsrc(getattr(f, "source", "") or "")
        if s:
            srcs[s.key] = s
    _LIVE_API = {"gnomad", "alphagenome"}   # queried live per-variant, not mirrored
    statuses = list(getattr(result, "provider_status", None) or [])
    dbs_queried = sorted({status.name for status in statuses})
    if not dbs_queried:
        dbs_queried = sorted(k for k in srcs if k not in _LIVE_API)
    apis_called = sorted(k for k in srcs if k in _LIVE_API)
    reference_records = sum(
        int(status.record_count or 0) for status in statuses
    ) if statuses else sum(_CORPUS_SCALE.get(k, 0) for k in srcs)
    try:
        input_bytes = os.path.getsize(path)
    except OSError:
        input_bytes = 0
    return {
        "ai_predictions": (result.scan_stats or {}).get("ai_predictions", {}),
        "input_bytes": input_bytes,
        "markers_scanned": (result.scan_stats or {}).get(
            "markers_scanned", len({f.marker for f in findings})
        ),
        "findings_total": len(findings),
        "classified": classified,
        "uncertain": uncertain,
        "local_dbs_queried": dbs_queried,
        "live_apis_called": [srcs[k].name for k in apis_called],
        "reference_records_scanned": reference_records,
        "reference_variants_scanned": reference_records,
    }


def _disclaimer_path() -> str:
    """DNA-Report is the product, so it owns the user-facing disclaimer text
    (bio-core's own DISCLAIMER.md says the product owns it). Bundled as package
    data so it is present in the deployed container."""
    from pathlib import Path
    return str(Path(__file__).parent / "docs" / "DISCLAIMER.md")


def _marker_url(marker: str) -> str | None:
    """Map a marker id to a public record (product-level domain knowledge; kept
    out of organism-agnostic bio-core). CpG probe -> EWAS Catalog; rsID -> dbSNP;
    chrom:pos and chrom-pos-ref-alt -> UCSC browser."""
    m = marker.strip()
    if not m:
        return None
    # Illumina probe ids: 'cg…' for CpG, 'ch.2.2242072R' for non-CpG. Matching a
    # bare 'ch' prefix also swallowed every 'chr…' marker, which sent genome
    # coordinates to the methylation catalogue and left the UCSC branch below
    # unreachable. The dot is what distinguishes a probe from a chromosome.
    if m.startswith("cg") or m.startswith("ch."):
        return f"https://www.ewascatalog.org/?query={m}"
    if m.startswith("rs") and m[2:].isdigit():
        return f"https://www.ncbi.nlm.nih.gov/snp/{m}"
    if m.startswith("chr") and ":" in m:
        return f"https://genome.ucsc.edu/cgi-bin/hgTracks?db=hg38&position={m}"
    # 'chrom-pos-ref-alt', the callset/ClinVar key every genome finding carries.
    # Only chrom and pos are used: the allele fields are free text (an indel
    # carries whole sequences) and the browser locates by position anyway.
    parts = m.split("-")
    if len(parts) >= 3 and parts[1].isdigit():
        chrom = parts[0] if parts[0].startswith("chr") else f"chr{parts[0]}"
        return ("https://genome.ucsc.edu/cgi-bin/hgTracks?db=hg38"
                f"&position={chrom}:{parts[1]}-{parts[1]}")
    return None


def render(result: ReportResult, out_html: str = "report.html") -> str:
    """Render the merged findings through bio-core's renderer (one report,
    grouped by category then marker, robust first, single disclaimer)."""
    from biocore.report.render import render_html
    html = render_html(result.findings, result.provider_status,
                       disclaimer_path=_disclaimer_path(),
                       title="DNA-Report", marker_url=_marker_url,
                       scan_stats=result.scan_stats,
                       read_first=list(getattr(result, "read_first", None) or []))
    with open(out_html, "w") as fh:
        fh.write(html)
    return out_html
