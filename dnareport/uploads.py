# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 GoodAncestor
"""Upload handling for the web front door: unwrap archives, cap size, and turn
every failure into something a person can act on.

Why this module exists
----------------------
The front door used to answer "I could not use your file" with HTTP 200 and a
JSON body. The browser dropped that into a one-line status field, so a failed
upload looked identical to nothing happening at all. Uploads must fail *loudly*:
a real status code, a stable machine-readable `error.code`, and a sentence that
says what to do next.

Two upload realities this module handles:

  1. **Consumer exports arrive as archives.** 23andMe, AncestryDNA, MyHeritage
     and FTDNA all hand the user a ZIP. Asking people to unzip first is a bad
     answer, so a ZIP is unwrapped here and the genotype member inside it is what
     gets analysed. (The browser also unwraps before uploading — see landing.py —
     which is what actually keeps a ZIP off the wire. This is the server-side
     backstop for API callers and for anything the browser path misses.)

  2. **Uploads must be bounded.** A pre-read size cap keeps a hostile or
     mistaken upload from filling the front door's disk.

Error bodies are a fixed shape so the page can render them well:

    {"error": {"code", "title", "message", "hint", "accepted"?}, "detail": str}

`detail` is retained because FastAPI's own HTTPException bodies use it and some
callers already read it; `error` is what the UI renders.
"""
from __future__ import annotations

import gzip
import os
import re
import tempfile
import zipfile
from contextlib import contextmanager

# Cap for the inline front door. Real consumer genotype exports are 15-25 MB
# uncompressed; whole-genome VCFs and arrays are far larger and belong on the
# large-file (R2) path, not here.
#
# The ceiling is set by the EDGE, not by us: Cloudflare refuses a request body
# over its per-plan limit before the app is reached at all, so any value above
# that limit is unenforceable — the app simply never sees those requests. The
# zone is on Business, whose limit is 200 MB, so this sits just under it with
# room for multipart overhead. The previous 256 MB was above the edge cap and
# therefore dead: no request that large could ever have arrived to be refused.
#
# The landing page derives its own routing threshold from this number (see
# landing.py) so the client and the server cannot disagree about what is too big.
# Raising it past the edge limit is not dangerous — an oversized upload now falls
# back to the parts flow rather than dead-ending — but it is still fiction.
MAX_UPLOAD_BYTES = int(os.environ.get("DNAREPORT_MAX_UPLOAD_BYTES", 180 * 1024 * 1024))

# Ceiling for the instant DIRECT-TO-STORAGE path (/upload/sign -> /analyze/r2),
# measured on the file as uploaded.
#
# Unrelated to MAX_UPLOAD_BYTES above: that one exists because the edge caps
# request bodies, and this path has no request body to cap — the bytes go to R2
# and never cross the front door. What bounds this instead is what the light app
# box can interpret while somebody waits. A 23andMe zip is ~6 MB, an AncestryDNA
# export ~8 MB, a genotype-derived VCF.gz ~40 MB; all decompress to variant counts
# the inline path already handles. Beyond that it is a different order of work and
# belongs on the queue.
#
# Lives here rather than in web.py so the landing page can import it without a
# circular import, and so the page's routing threshold is the server's own number
# rather than a second opinion that can drift.
INLINE_R2_MAX = int(os.environ.get("DNAREPORT_INLINE_R2_MAX", 64 * 1024 * 1024))
MAX_EXPANDED_BYTES = int(os.environ.get("DNAREPORT_MAX_EXPANDED_BYTES", 4 * 1024**3))
MAX_TEXT_RECORDS = int(os.environ.get("DNAREPORT_MAX_TEXT_RECORDS", 30_000_000))
MAX_TEXT_LINE = 4 * 1024**2
MIN_COVERAGE = 1
MAX_COVERAGE = 1000

# Shown to the user whenever we could not read a file. Kept in one place so the
# error page, the API body and the landing-page copy cannot drift apart.
ACCEPTED_FORMATS = [
    "23andMe raw data (.txt, or the .zip you downloaded)",
    "AncestryDNA / MyHeritage / FamilyTreeDNA / LivingDNA export (.txt or .csv, zipped is fine)",
    "VCF genome (.vcf or .vcf.gz)",
    "Methylation beta-value table (.csv)",
    "modkit bedMethyl methylation calls (.bed, .bedmethyl)",
    "Illumina IDAT array file (.idat) — large-file upload",
    "ONT modBAM (.bam, .modbam) — large-file upload",
    "Oxford Nanopore raw signal (.pod5) — configured Nanopore worker required",
]

# Archive members that are never the data: checksums, readmes, macOS resource
# forks. Skipped so a ZIP containing "__MACOSX/._genome.txt" picks the real file.
_ARCHIVE_NOISE = ("__macosx/", ".ds_store", "readme", "license", "checksum", ".md5")


class UploadError(Exception):
    """An upload we could not use, carrying everything the UI needs to explain it.

    Raised instead of HTTPException so the web layer decides the response shape
    (JSON for the API, a rendered page for a browser) in exactly one place.
    """

    def __init__(self, code: str, title: str, message: str, *, hint: str = "",
                 status: int = 400, accepted: bool = False):
        super().__init__(message)
        self.code = code
        self.title = title
        self.message = message
        self.hint = hint
        self.status = status
        self.accepted = accepted

    def body(self) -> dict:
        err = {"code": self.code, "title": self.title, "message": self.message}
        if self.hint:
            err["hint"] = self.hint
        if self.accepted:
            err["accepted"] = ACCEPTED_FORMATS
        # `detail` mirrors FastAPI's own error shape for callers that read it.
        return {"error": err, "detail": self.message}


async def stream_to_disk(upload, dest: str) -> int:
    """Copy an UploadFile to `dest` in chunks, aborting past MAX_UPLOAD_BYTES.

    Chunked rather than `await upload.read()` so an oversized upload is refused
    part-way through instead of being fully materialised in memory first — the
    cap is only a real cap if nothing before it has to hold the whole file.
    Returns the number of bytes written.
    """
    written = 0
    with open(dest, "wb") as fh:
        while chunk := await upload.read(1024 * 1024):
            written += len(chunk)
            if written > MAX_UPLOAD_BYTES:
                fh.close()
                try:
                    os.unlink(dest)
                except OSError:
                    pass
                check_size(written)          # raises the 413
            fh.write(chunk)
    check_size(written)                      # catches the empty-file case
    return written


def check_size(n_bytes: int) -> None:
    """Reject an oversized or empty upload."""
    if n_bytes > MAX_UPLOAD_BYTES:
        mb = MAX_UPLOAD_BYTES // (1024 * 1024)
        raise UploadError(
            "too_large",
            "That file is too large for the instant analysis",
            f"This upload is {n_bytes / (1024 * 1024):.0f} MB; the instant path accepts "
            f"up to {mb} MB.",
            hint="Whole-genome sequencing files and raw arrays go through the "
                 "large-file upload instead, which streams the file in parts.",
            status=413)
    if n_bytes == 0:
        raise UploadError(
            "empty_file",
            "That file is empty",
            "The uploaded file contains no data at all (0 bytes).",
            hint="If you exported this from a testing service, re-download it — a "
                 "0-byte file usually means the download was interrupted.",
            status=400)


def _input_limit():
    return UploadError("input_limit", "This file exceeds the analysis limits",
                       "The expanded file, record count, or individual line is too large.",
                       hint="Upload a smaller export without changing its format.", status=413)


def bounded_copy(src, dst, limit: int) -> None:
    written = 0
    while chunk := src.read(1024 * 1024):
        written += len(chunk)
        if written > limit:
            raise _input_limit()
        dst.write(chunk)


def unwrap_archive(path: str, scratch: str, *, limit=None) -> tuple[str, str | None]:
    """If `path` is a ZIP, extract its genotype member into `scratch`.

    Returns `(path_to_analyse, note)` where `note` is a human sentence about the
    unwrapping (or None if the file was not an archive). A `.gz` is passed
    through untouched — `detect` and the parsers already read gzip directly.

    The member is chosen as the largest non-noise entry, which is reliably the
    genotype table in every consumer export we have seen. Extraction is done by
    reading the member and writing it ourselves, never `extractall`, so a
    malicious archive cannot write outside `scratch` via traversal entries.
    """
    if not zipfile.is_zipfile(path):
        return path, None

    try:
        with zipfile.ZipFile(path) as zf:
            members = [
                zi for zi in zf.infolist()
                if not zi.is_dir()
                and zi.file_size > 0
                and not any(bit in zi.filename.lower() for bit in _ARCHIVE_NOISE)
            ]
            if not members:
                raise UploadError(
                    "empty_archive",
                    "That ZIP has nothing we can read in it",
                    "The archive opened, but every entry inside it was empty or was a "
                    "readme/checksum rather than genetic data.",
                    hint="Open the ZIP and upload the data file inside it directly — "
                         "for a 23andMe export that is the .txt file.",
                    status=415, accepted=True)

            # Guard against a decompression bomb: refuse before writing anything.
            biggest = max(members, key=lambda zi: zi.file_size)
            if limit is None:
                check_size(biggest.file_size)
                limit = MAX_UPLOAD_BYTES
            elif biggest.file_size > limit:
                raise _input_limit()

            # Flatten the name so nested paths cannot escape the scratch dir.
            safe = os.path.basename(biggest.filename)
            if safe in {"", ".", ".."}:
                safe = "upload.txt"
            out = os.path.join(scratch, safe)
            with zf.open(biggest) as src, open(out, "xb") as dst:
                bounded_copy(src, dst, limit)
    except UploadError:
        raise
    except (zipfile.BadZipFile, OSError, RuntimeError) as exc:
        raise UploadError(
            "unreadable_archive",
            "We could not open that ZIP",
            "The file looks like a ZIP archive but could not be read.",
            hint="If the archive is password-protected or was only partly "
                 "downloaded, unzip it yourself and upload the file inside.",
            status=415) from exc

    return out, f"Unpacked {os.path.basename(biggest.filename)} from the uploaded archive."


@contextmanager
def prepare_upload(path: str, scratch: str, *, expanded_limit=None):
    """Normalize once before choosing a parser or inspecting the VCF header."""
    from .detect import InputKind, detect
    limit = MAX_EXPANDED_BYTES if expanded_limit is None else expanded_limit
    with tempfile.TemporaryDirectory(prefix="prepared-", dir=scratch) as prepared:
        local, note = unwrap_archive(path, prepared, limit=limit)
        notes = [note] if note else []
        with open(local, "rb") as f:
            compressed = f.read(2) == b"\x1f\x8b"
        # BAM is itself a BGZF container, not a compressed text input.
        binary = local.lower().endswith((".bam", ".modbam", ".idat", ".pod5"))
        if compressed and not binary:
            name = os.path.basename(local)
            name = name[:-3] if name.lower().endswith(".gz") else "decoded-" + name
            if name in {"", ".", ".."}:
                name = "decoded.txt"
            target = os.path.join(prepared, "expanded")
            os.mkdir(target)
            target = os.path.join(target, name)
            try:
                with gzip.open(local, "rb") as src, open(target, "xb") as dst:
                    bounded_copy(src, dst, limit)
            except (OSError, EOFError) as exc:
                raise UploadError("unreadable_archive", "We could not open that gzip file",
                                  "The compressed file is incomplete or invalid.", status=415) from exc
            local = target
        elif note and os.path.getsize(local) > limit:
            raise _input_limit()
        if not binary:
            if os.path.getsize(local) > limit:
                raise _input_limit()
            with open(local, "rb") as stream:
                records = 0
                while line := stream.readline(MAX_TEXT_LINE + 1):
                    records += 1
                    if len(line) > MAX_TEXT_LINE or records > MAX_TEXT_RECORDS:
                        raise _input_limit()
        kind = detect(local)
        if kind == InputKind.UNKNOWN:
            raise UploadError("unrecognised_format", "We could not tell what kind of file this is",
                              "The file does not match a supported genotype or methylation format.",
                              hint="Upload the original export or a supported file inside the archive.",
                              status=415, accepted=True)
        samples = None
        if kind == InputKind.VCF:
            try:
                from biocore.variants.carried import n_samples
                samples = n_samples(local)
            except (ValueError, OSError) as exc:
                raise UploadError("unreadable_vcf", "We could not read the VCF header",
                                  "The VCF is incomplete or its header is invalid.", status=415) from exc
            if not samples:
                raise UploadError("vcf_without_samples", "This VCF has no sample columns",
                                  "An individual report needs genotypes for at least one sample.",
                                  status=415)
        yield local, kind, samples, notes


def sanitize_note(note: str, scratch: str, display_name: str) -> str:
    """Replace server-side scratch paths in an engine note with the user's own
    filename. Engine notes interpolate the path they were handed, which would
    otherwise expose the front door's temp directory layout in the UI."""
    if not note:
        return note
    out = note
    # Longest match first: the full path to the analysed file becomes the name
    # the user actually chose, then any other reference to the scratch dir is
    # dropped. Doing this in the other order left nothing for the filename
    # substitution to match, so notes came out as "/genome.txt" with a stray
    # leading slash instead of "genome.txt".
    if scratch and display_name:
        out = out.replace(os.path.join(scratch, display_name), display_name)
    if scratch:
        out = out.replace(scratch.rstrip("/") + "/", "").replace(scratch, "")
    # Safety net for a path built from a scratch dir other than this request's.
    # Scoped to OUR prefix rather than to /tmp and /var generally: the broad
    # version also rewrote legitimate paths an engine may cite (a mirror
    # database under /var, say), and a plain "//" collapse corrupted every URL
    # in a note — "https://..." came out as "https:/...".
    out = re.sub(r"\S*/dnr-web-[^/\s]+/(\S+)", r"\1", out)
    return out.strip()
