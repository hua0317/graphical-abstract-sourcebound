#!/usr/bin/env python3
"""Parse graphical-abstract inputs into source-bound, mechanical review artifacts.

This module deliberately does not choose an editing source or make scientific
claims.  It inventories actual files, extracts available text without OCR, and
builds candidates whose quotes remain locatable in the saved text.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from common import base_result, case_identifier, read_json, sha256_file, write_json, write_text
from data import profile_table

MAX_INPUT_FILES = 100
MAX_FILE_BYTES = 128 * 1024 * 1024
MAX_TOTAL_INPUT_BYTES = 512 * 1024 * 1024
MAX_TEXT_CHARS = 2_000_000
MAX_EVIDENCE = 120
SUBPROCESS_TIMEOUT = 120

TEXT_SUFFIXES = {".md", ".txt"}
TABLE_SUFFIXES = {".csv", ".tsv", ".json"}
FIGURE_SUFFIXES = {".svg", ".png", ".jpg", ".jpeg"}


class Warnings:
    """Ordered, duplicate-free warning collection."""

    def __init__(self) -> None:
        self.items: List[str] = []
        self._seen = set()

    def add(self, message: str) -> None:
        message = str(message)
        if message not in self._seen:
            self._seen.add(message)
            self.items.append(message)


def _error_text(exc: BaseException, limit: int = 1000) -> str:
    text = "{}: {}".format(type(exc).__name__, exc)
    return text if len(text) <= limit else text[:limit] + "...[truncated]"


def _normalise(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "")
    text = text.replace("ﬁ", "fi").replace("ﬂ", "fl")
    text = re.sub(r"(\w)-\s*\r?\n\s*(\w)", r"\1\2", text)
    return re.sub(r"\s+", " ", text).strip().casefold()


def _warn_file(warnings: Warnings, relative: str, message: str) -> None:
    warnings.add("{}: {}".format(relative, message))


def _is_within(path: Path, directory: Path) -> bool:
    try:
        path.relative_to(directory)
        return True
    except ValueError:
        return False


def _inventory(
    input_dir: Path,
    case_path: Path,
    output_dir: Path,
    work_dir: Path,
    warnings: Warnings,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Walk real inputs, hashing only files admitted by the content budgets."""
    try:
        root = input_dir.expanduser().resolve(strict=True)
    except OSError as exc:
        raise ValueError("Input directory cannot be resolved: {}".format(_error_text(exc))) from exc
    if not root.is_dir():
        raise ValueError("--input is not a directory: {}".format(root))

    discovered: List[Tuple[str, Path]] = []
    case_resolved = case_path.expanduser().resolve()

    def walk_error(exc: OSError) -> None:
        warnings.add("Input walk error: {}".format(_error_text(exc)))

    for current, directories, files in os.walk(str(root), topdown=True, followlinks=False, onerror=walk_error):
        current_path = Path(current)
        kept = []
        for name in sorted(directories):
            candidate = current_path / name
            try:
                resolved = candidate.resolve()
            except OSError:
                resolved = candidate.absolute()
            if _is_within(resolved, output_dir) or _is_within(resolved, work_dir):
                continue
            kept.append(name)
        directories[:] = kept
        for name in sorted(files):
            path = current_path / name
            try:
                relative = path.relative_to(root).as_posix()
            except ValueError:
                continue
            # case.json supplies the contract rather than scientific evidence and
            # is excluded.  task.md remains a hashed workorder text source so its
            # exact language can support requested edits without weakening eids.
            if relative.casefold() == "case.json":
                continue
            try:
                if path.resolve() == case_resolved:
                    continue
            except OSError:
                pass
            discovered.append((relative, path))
    discovered.sort(key=lambda item: item[0].casefold())

    if len(discovered) > MAX_INPUT_FILES:
        warnings.add(
            "Input contains {} files; only the first {} sorted files are eligible for content processing.".format(
                len(discovered), MAX_INPUT_FILES
            )
        )

    records: List[Dict[str, Any]] = []
    processable: List[Dict[str, Any]] = []
    accepted_bytes = 0
    all_bytes = 0
    oversized_count = 0
    budget_skipped_count = 0
    for index, (relative, path) in enumerate(discovered):
        record: Dict[str, Any] = {
            "file": relative,
            "relative_path": relative,
            "size_bytes": None,
            "sha256": None,
            "extension": path.suffix.lower(),
            "processed": False,
            "skipped_reason": None,
        }
        records.append(record)
        try:
            if not path.is_file():
                raise ValueError("not a regular file")
            size = path.stat().st_size
            record["size_bytes"] = size
            all_bytes += size
        except (OSError, ValueError) as exc:
            record["skipped_reason"] = "inventory error: {}".format(_error_text(exc))
            _warn_file(warnings, relative, record["skipped_reason"])
            continue
        if index >= MAX_INPUT_FILES:
            record["skipped_reason"] = "file-count limit {}".format(MAX_INPUT_FILES)
            continue
        if size > MAX_FILE_BYTES:
            oversized_count += 1
            record["skipped_reason"] = "single-file limit {} bytes".format(MAX_FILE_BYTES)
            continue
        if accepted_bytes + size > MAX_TOTAL_INPUT_BYTES:
            budget_skipped_count += 1
            record["skipped_reason"] = "total-input limit {} bytes".format(MAX_TOTAL_INPUT_BYTES)
            continue
        try:
            record["sha256"] = sha256_file(path)
        except OSError as exc:
            record["skipped_reason"] = "hash error: {}".format(_error_text(exc))
            _warn_file(warnings, relative, record["skipped_reason"])
            continue
        accepted_bytes += size
        record["processed"] = True
        # The private path is used during this run and removed before serializing.
        record["_path"] = path
        processable.append(record)

    if oversized_count:
        warnings.add("{} input file(s) exceeded the 128 MiB single-file limit and were skipped.".format(oversized_count))
    if all_bytes > MAX_TOTAL_INPUT_BYTES or budget_skipped_count:
        warnings.add(
            "Input bytes are {} with a 512 MiB content budget; {} file(s) were skipped by that budget.".format(
                all_bytes, budget_skipped_count
            )
        )

    inventory = {
        "input_dir": str(root),
        "file_count": len(records),
        "content_processed_file_count": len(processable),
        "discovered_input_bytes": all_bytes,
        "content_processed_bytes": accepted_bytes,
        "limits": {
            "max_files": MAX_INPUT_FILES,
            "max_single_file_bytes": MAX_FILE_BYTES,
            "max_total_input_bytes": MAX_TOTAL_INPUT_BYTES,
        },
        "files": records,
        "warning": "sha256 is null for files excluded from content processing; see skipped_reason.",
    }
    return inventory, processable


def _pdf_with_fitz(path: Path) -> List[Dict[str, Any]]:
    import fitz  # type: ignore

    pages = []
    with fitz.open(str(path)) as document:
        for index, page in enumerate(document):
            pages.append({"page": index + 1, "text": page.get_text("text") or ""})
    return pages


def _pdf_with_pdftotext(path: Path) -> List[Dict[str, Any]]:
    completed = subprocess.run(
        ["pdftotext", "-layout", str(path), "-"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=SUBPROCESS_TIMEOUT,
        check=False,
    )
    if completed.returncode != 0:
        raise ValueError("pdftotext exited {}: {}".format(completed.returncode, (completed.stderr or "").strip()))
    output = completed.stdout or ""
    if output == "":
        return []
    chunks = output.split("\f")
    # pdftotext conventionally terminates the last real page with a form feed.
    if output.endswith("\f") and chunks:
        chunks.pop()
    return [{"page": index + 1, "text": text} for index, text in enumerate(chunks)]


def _pdf_with_pypdf(path: Path) -> List[Dict[str, Any]]:
    from pypdf import PdfReader  # type: ignore

    reader = PdfReader(str(path))
    return [
        {"page": index + 1, "text": page.extract_text() or ""}
        for index, page in enumerate(reader.pages)
    ]


def _extract_pdf(path: Path) -> Tuple[Optional[str], List[Dict[str, Any]], List[Dict[str, str]]]:
    attempts: List[Dict[str, str]] = []
    for backend, extractor in (
        ("PyMuPDF", _pdf_with_fitz),
        ("pdftotext -layout", _pdf_with_pdftotext),
        ("pypdf", _pdf_with_pypdf),
    ):
        try:
            return backend, extractor(path), attempts
        except (ImportError, FileNotFoundError) as exc:
            attempts.append({"backend": backend, "error": _error_text(exc)})
        except subprocess.TimeoutExpired:
            attempts.append({"backend": backend, "error": "timeout after {} seconds".format(SUBPROCESS_TIMEOUT)})
        except Exception as exc:
            attempts.append({"backend": backend, "error": _error_text(exc)})
    return None, [], attempts


def _docx_paragraphs(path: Path) -> List[Dict[str, Any]]:
    # Bound the decompressed main document independently of the ZIP file size.
    with zipfile.ZipFile(str(path)) as archive:
        info = archive.getinfo("word/document.xml")
        if info.file_size > 32 * 1024 * 1024:
            raise ValueError("word/document.xml exceeds the 32 MiB decompressed safety limit")
        xml_bytes = archive.read(info)
    root = ET.fromstring(xml_bytes)
    namespace = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    paragraphs = []
    for number, paragraph in enumerate(root.iter(namespace + "p"), start=1):
        pieces: List[str] = []
        for element in paragraph.iter():
            if element.tag == namespace + "t":
                pieces.append(element.text or "")
            elif element.tag == namespace + "tab":
                pieces.append("\t")
            elif element.tag in {namespace + "br", namespace + "cr"}:
                pieces.append("\n")
        paragraphs.append({"paragraph": number, "text": "".join(pieces)})
    return paragraphs


def _text_paragraphs(text: str) -> List[Dict[str, Any]]:
    blocks = re.split(r"(?:\r?\n)[ \t]*(?:\r?\n)", text)
    return [{"paragraph": index, "text": block} for index, block in enumerate(blocks, start=1)]


def _page_directory(relative: str, sha256: str) -> str:
    stem = re.sub(r"[^A-Za-z0-9_.-]+", "-", relative).strip("-.") or "document"
    return "{}-{}".format(stem[-96:], sha256[:12])


def _finalize_text_source(
    source: Dict[str, Any],
    remaining_chars: int,
    work_dir: Path,
) -> int:
    """Apply the global character budget and return saved character count."""
    original_length = len(source.get("text", ""))
    source["text_chars_original"] = original_length
    source["truncated"] = False
    if source.get("pages"):
        # Include form-feed delimiters in the global budget, while keeping each
        # saved page and its page-N.txt file exactly consistent.
        page_count = len(source["pages"])
        content_budget = max(0, remaining_chars - max(0, page_count - 1))
        used = 0
        safe = _page_directory(source["file"], source["sha256"])
        page_paths = []
        for page in source["pages"]:
            text = page.get("text", "")
            allowance = max(0, content_budget - used)
            if len(text) > allowance:
                page["text"] = text[:allowance]
                page["omitted_by_text_limit"] = True
                source["truncated"] = True
            page_text = page["text"]
            used += len(page_text)
            relative_page = "pages/{}/page-{}.txt".format(safe, page["page"])
            write_text(work_dir / relative_page, page_text)
            page_paths.append(relative_page)
        if original_length > remaining_chars:
            source["truncated"] = True
        source["page_text_files"] = page_paths
        source["text"] = "\f".join(page["text"] for page in source["pages"])
    elif "paragraphs" in source:
        if original_length > remaining_chars:
            source["truncated"] = True
            # Rebuild truncated text and paragraphs together.  This may replace
            # blank-line delimiter spelling, but never rewrites a saved quote.
            content_budget = max(0, remaining_chars - 2 * max(0, len(source["paragraphs"]) - 1))
            used = 0
            for paragraph in source["paragraphs"]:
                text = paragraph.get("text", "")
                allowance = max(0, content_budget - used)
                paragraph["text"] = text[:allowance]
                used += len(paragraph["text"])
            source["text"] = "\n\n".join(item["text"] for item in source["paragraphs"])
    else:
        text = source.get("text", "")
        if len(text) > remaining_chars:
            source["text"] = text[:remaining_chars]
            source["truncated"] = True
    saved_length = len(source.get("text", ""))
    source["text_chars_saved"] = saved_length
    return saved_length


def _extract_text_sources(
    processable: List[Dict[str, Any]],
    work_dir: Path,
    warnings: Warnings,
) -> Tuple[List[Dict[str, Any]], bool]:
    sources: List[Dict[str, Any]] = []
    remaining = MAX_TEXT_CHARS
    any_truncated = False
    wanted = {".pdf", ".docx"} | TEXT_SUFFIXES
    for record in processable:
        suffix = record["extension"]
        if suffix not in wanted:
            continue
        path: Path = record["_path"]
        relative = record["file"]
        source: Dict[str, Any] = {
            "file": relative,
            "sha256": record["sha256"],
            "backend": None,
            "pages": [],
            "text": "",
        }
        try:
            if suffix == ".pdf":
                backend, pages, attempts = _extract_pdf(path)
                source["backend_attempts"] = attempts
                if backend is None:
                    raise ValueError("no PDF text backend succeeded")
                source["backend"] = backend
                source["pages"] = pages
                source["text"] = "\f".join(page["text"] for page in pages)
                empty_pages = [page["page"] for page in pages if not page["text"].strip()]
                if empty_pages:
                    _warn_file(
                        warnings,
                        relative,
                        "page(s) {} have no extractable text (possible scan); OCR was not used.".format(empty_pages),
                    )
                elif not pages:
                    _warn_file(warnings, relative, "no PDF pages/text were extractable; OCR was not used.")
            elif suffix == ".docx":
                source["backend"] = "zip/XML word/document.xml"
                source["paragraphs"] = _docx_paragraphs(path)
                source["text"] = "\n\n".join(p["text"] for p in source["paragraphs"])
            else:
                source["backend"] = "direct UTF-8 read"
                with open(path, "r", encoding="utf-8-sig", newline="") as handle:
                    text = handle.read()
                source["text"] = text
                source["paragraphs"] = _text_paragraphs(text)
            if suffix != ".pdf" and not source["text"].strip():
                _warn_file(warnings, relative, "no text was extracted; OCR/fabrication was not used.")
        except Exception as exc:
            source["error"] = _error_text(exc)
            source["pages"] = []
            source["paragraphs"] = []
            source["text"] = ""
            _warn_file(warnings, relative, "text extraction failed: {}".format(source["error"]))
        saved = _finalize_text_source(source, remaining, work_dir)
        remaining = max(0, remaining - saved)
        if source["truncated"]:
            any_truncated = True
            _warn_file(warnings, relative, "extracted text was truncated by the 2,000,000-character global limit.")
        sources.append(source)
    return sources, any_truncated


_SENTENCE_BOUNDARY = re.compile(
    r"(?:\r?\n)[ \t]*(?:\r?\n)+|[。！？!?]+[”’\"']*|\.(?=\s|$)"
)
_KEYWORDS = {
    "purpose": re.compile(r"研究目的|目的|旨在|objective|aim(?:s|ed)?|purpose|hypothes", re.I),
    "methods": re.compile(r"方法|材料|实验|method|material|experiment|protocol|assay|simulat|characteriz", re.I),
    "results": re.compile(r"结果|表明|显示|提高|降低|result|show|demonstrat|increase|decrease|improv|yield", re.I),
    "conclusion": re.compile(r"结论|综上|conclusion|conclude|overall", re.I),
    "relationship": re.compile(r"激活|抑制|相关|促进|activat|inhibit|correlat|associat|suppress|promot", re.I),
}


def _sentences(text: str) -> Iterable[str]:
    start = 0
    for match in _SENTENCE_BOUNDARY.finditer(text):
        chunk = text[start:match.end()].strip()
        if chunk:
            yield chunk
        start = match.end()
    if start < len(text):
        chunk = text[start:].strip()
        if chunk:
            yield chunk


def _mechanical_score(sentence: str) -> int:
    score = 2 if re.search(r"\d", sentence) else 0
    score += sum(2 for pattern in _KEYWORDS.values() if pattern.search(sentence))
    return score


def _build_evidence(sources: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Balanced round-robin selection with explicit source carried in each tuple."""
    per_source: List[Tuple[str, List[Tuple[int, int, str, str]]]] = []
    for source in sources:
        if source.get("error") or not source.get("text"):
            continue
        source_normalised = _normalise(source["text"])
        if source.get("pages"):
            units = [("page {}".format(p["page"]), p.get("text", "")) for p in source["pages"]]
        else:
            units = [("paragraph {}".format(p["paragraph"]), p.get("text", "")) for p in source.get("paragraphs", [])]
        ranked: List[Tuple[int, int, str, str]] = []
        seen = set()
        order = 0
        for locator, text in units:
            for quote in _sentences(text):
                quote = quote.strip()
                normalised = _normalise(quote)
                if not normalised or normalised in seen or normalised not in source_normalised:
                    continue
                score = _mechanical_score(quote)
                if score:
                    ranked.append((-score, order, locator, quote))
                    seen.add(normalised)
                    order += 1
        ranked.sort(key=lambda item: (item[0], item[1]))
        if ranked:
            per_source.append((source["file"], ranked))
    chosen: List[Tuple[str, Tuple[int, int, str, str]]] = []
    depth = 0
    while len(chosen) < MAX_EVIDENCE:
        added = False
        for source_file, ranked in per_source:
            if depth < len(ranked):
                chosen.append((source_file, ranked[depth]))
                added = True
                if len(chosen) == MAX_EVIDENCE:
                    break
        if not added:
            break
        depth += 1
    return [
        {"id": "E{:03d}".format(index), "source_file": source_file, "locator": item[2], "quote": item[3]}
        for index, (source_file, item) in enumerate(chosen, start=1)
    ]


def _profile_tables(processable: List[Dict[str, Any]], warnings: Warnings) -> List[Dict[str, Any]]:
    profiles = []
    for record in processable:
        if record["extension"] not in TABLE_SUFFIXES:
            continue
        output: Dict[str, Any] = {
            "file": record["file"],
            "sha256": record["sha256"],
        }
        try:
            if record["extension"] == ".json":
                # Workorders and drawing specifications are legitimate inputs,
                # not malformed data tables.  Only profile JSON shapes that the
                # data loader actually accepts; retain other JSON as unclassified
                # configuration for the Agent rather than emitting a false error.
                with open(record["_path"], "r", encoding="utf-8-sig") as handle:
                    payload = json.load(handle)
                tabular = isinstance(payload, list) or (
                    isinstance(payload, dict) and any(isinstance(payload.get(key), list) for key in ("data", "records"))
                )
                if not tabular:
                    output["profile"] = None
                    output["status"] = "non_tabular_json_or_configuration"
                    profiles.append(output)
                    continue
            # profile_table loads and analyses the complete table, not a sample.
            output["profile"] = profile_table(str(record["_path"]))
        except Exception as exc:
            output["profile"] = None
            output["error"] = _error_text(exc)
            _warn_file(warnings, record["file"], "table profiling error: {}".format(output["error"]))
        profiles.append(output)
    return profiles


def _local_name(name: str) -> str:
    return name.rsplit("}", 1)[-1]


def _inspect_svg(path: Path) -> Dict[str, Any]:
    root = ET.parse(str(path)).getroot()
    element_ids = []
    texts = []
    css = []
    style_hints = []
    image_references = []
    references = []
    for element in root.iter():
        tag = _local_name(element.tag)
        element_id = element.get("id")
        if element_id is not None:
            element_ids.append(element_id)
        if tag == "text":
            texts.append({"element_id": element_id, "text": "".join(element.itertext())})
        if tag == "style":
            css.append({"element_id": element_id, "text": "".join(element.itertext())})
        attributes = {}
        for key, value in element.attrib.items():
            local = _local_name(key)
            if local in {"style", "class", "fill", "stroke", "font-family", "font-size", "display", "visibility", "opacity"}:
                attributes[local] = value
            if local == "href":
                ref = {"tag": tag, "element_id": element_id, "attribute": key, "value": value}
                references.append(ref)
                if tag == "image":
                    image_references.append(ref)
        if attributes:
            style_hints.append({"tag": tag, "element_id": element_id, "attributes": attributes})
    css_urls = []
    for style in css:
        css_urls.extend(re.findall(r"url\(\s*['\"]?([^'\")\s]+)", style["text"]))
    for hint in style_hints:
        inline = hint["attributes"].get("style", "")
        css_urls.extend(re.findall(r"url\(\s*['\"]?([^'\")\s]+)", inline))
    return {
        "width": root.get("width"),
        "height": root.get("height"),
        "viewBox": root.get("viewBox"),
        "element_ids": element_ids,
        "texts": texts,
        "image_references": image_references,
        "references": references,
        "css": css,
        "css_urls": css_urls,
        "style_hints": style_hints,
    }


def _png_dimensions(path: Path) -> Tuple[int, int]:
    with open(path, "rb") as handle:
        header = handle.read(24)
    if len(header) < 24 or header[:8] != b"\x89PNG\r\n\x1a\n" or header[12:16] != b"IHDR":
        raise ValueError("not a PNG with a complete IHDR header")
    return struct.unpack(">II", header[16:24])


def _jpeg_dimensions(path: Path) -> Tuple[int, int]:
    sof = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
    with open(path, "rb") as handle:
        if handle.read(2) != b"\xff\xd8":
            raise ValueError("not a JPEG SOI stream")
        while True:
            prefix = handle.read(1)
            if not prefix:
                break
            if prefix != b"\xff":
                continue
            marker_data = handle.read(1)
            while marker_data == b"\xff":
                marker_data = handle.read(1)
            if not marker_data:
                break
            marker = marker_data[0]
            if marker in {0xD8, 0xD9} or 0xD0 <= marker <= 0xD7:
                continue
            length_bytes = handle.read(2)
            if len(length_bytes) != 2:
                break
            length = struct.unpack(">H", length_bytes)[0]
            if length < 2:
                raise ValueError("invalid JPEG segment length")
            if marker in sof:
                data = handle.read(5)
                if len(data) != 5:
                    break
                height, width = struct.unpack(">HH", data[1:5])
                return width, height
            handle.seek(length - 2, os.SEEK_CUR)
    raise ValueError("JPEG dimensions were not found")


def _raster_dimensions(path: Path) -> Tuple[str, Dict[str, Any]]:
    pillow_error = None
    try:
        from PIL import Image  # type: ignore
        with Image.open(str(path)) as image:
            return "Pillow", {"width": image.width, "height": image.height, "format": image.format, "mode": image.mode}
    except ImportError:
        pass
    except Exception as exc:
        # A minimal header reader can still provide honest dimensions when a
        # raster decoder rejects later pixel data.
        pillow_error = exc
    try:
        if path.suffix.lower() == ".png":
            width, height = _png_dimensions(path)
        else:
            width, height = _jpeg_dimensions(path)
    except Exception as standard_error:
        if pillow_error is not None:
            raise ValueError(
                "Pillow: {}; standard header parser: {}".format(
                    _error_text(pillow_error), _error_text(standard_error)
                )
            ) from standard_error
        raise
    return "standard library", {"width": width, "height": height}


def _inspect_figures(processable: List[Dict[str, Any]], warnings: Warnings) -> List[Dict[str, Any]]:
    figures = []
    for record in processable:
        suffix = record["extension"]
        if suffix not in FIGURE_SUFFIXES:
            continue
        output: Dict[str, Any] = {
            "file": record["file"],
            "sha256": record["sha256"],
            "type": "svg" if suffix == ".svg" else suffix.lstrip("."),
        }
        try:
            if suffix == ".svg":
                output.update(_inspect_svg(record["_path"]))
                output["backend"] = "xml.etree.ElementTree"
            else:
                backend, dimensions = _raster_dimensions(record["_path"])
                output.update(dimensions)
                output["backend"] = backend
        except Exception as exc:
            output["error"] = _error_text(exc)
            _warn_file(warnings, record["file"], "figure inspection error: {}".format(output["error"]))
        figures.append(output)
    return figures


def _write_plan_if_requested(spec_value: Optional[str], case: Dict[str, Any], warnings: Warnings) -> Dict[str, Any]:
    if not spec_value:
        return {"requested": False, "created": False, "path": None}
    path = Path(spec_value).expanduser()
    if path.exists():
        return {"requested": True, "created": False, "path": str(path), "reason": "existing spec preserved"}
    if path.parent and not path.parent.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
    plan = {
        "schema_version": "source-bound-ga/3.0",
        "case_id": case_identifier(case),
        "mode": "abstract",
        "canvas": {"width": 1600, "height": 900, "dpi": 300, "background": "#FFFFFF",
                   "font_family": "Arial, Noto Sans CJK SC, sans-serif", "exports": ["png", "pdf"]},
        "layout": "hero",
        "title": None,
        "narrative": {role: {"text": "", "eid": ""} for role in ("problem", "method", "result", "conclusion")},
        "panels": [],
        "evidence": {},
        "edit": {"source_file": "", "operations": [], "overlays": []},
        "contract_values": {},
        "uncertainties": [],
        "human_confirm": [],
        "limitations": [],
    }
    write_json(path, plan)
    return {"requested": True, "created": True, "path": str(path)}


def _material_roles(inventory: Dict[str, Any]) -> List[Dict[str, Any]]:
    roles = []
    for record in inventory["files"]:
        suffix = record["extension"]
        if record["file"].casefold() == "task.md":
            candidates = ["workorder_text_source"]
        elif suffix in {".pdf", ".docx"} | TEXT_SUFFIXES:
            candidates = ["text_source_candidate"]
        elif suffix in TABLE_SUFFIXES:
            candidates = ["table_data_candidate"]
        elif suffix in FIGURE_SUFFIXES:
            candidates = ["figure_source_candidate"]
        else:
            candidates = ["unclassified_input_candidate"]
        roles.append({
            "source_file": record["file"],
            "candidate_roles": candidates,
            "basis": "file extension and successful inventory only; no filename/content scientific inference",
            "content_processed": record["processed"],
        })
    return roles


def _public_inventory(inventory: Dict[str, Any]) -> Dict[str, Any]:
    return {
        key: (
            [{k: v for k, v in record.items() if not k.startswith("_")} for record in value]
            if key == "files" else value
        )
        for key, value in inventory.items()
    }


def _write_artifacts(
    case: Dict[str, Any],
    case_path: Path,
    input_dir: Path,
    output_dir: Path,
    work_dir: Path,
    spec_value: Optional[str],
    warnings: Warnings,
) -> Dict[str, Any]:
    case_hash = None
    try:
        case_hash = sha256_file(case_path)
    except OSError as exc:
        warnings.add("case.json could not be hashed after the startup stub: {}".format(_error_text(exc)))

    task_path = input_dir.expanduser() / "task.md"
    task_text = ""
    task_hash = None
    try:
        with open(task_path, "r", encoding="utf-8-sig", newline="") as handle:
            task_text = handle.read()
        task_hash = sha256_file(task_path)
    except Exception as exc:
        warnings.add("task.md was not read: {}".format(_error_text(exc)))

    inventory, processable = _inventory(input_dir, case_path, output_dir.resolve(), work_dir.resolve(), warnings)
    public_inventory = _public_inventory(inventory)
    write_json(work_dir / "input_inventory.json", public_inventory)
    text_sources, text_truncated = _extract_text_sources(processable, work_dir, warnings)
    write_json(work_dir / "text_sources.json", text_sources)
    evidence = _build_evidence(text_sources)
    write_json(work_dir / "evidence_candidates.json", evidence)
    profiles = _profile_tables(processable, warnings)
    write_json(work_dir / "data_profiles.json", profiles)
    figures = _inspect_figures(processable, warnings)
    write_json(work_dir / "figure_sources.json", figures)
    plan = _write_plan_if_requested(spec_value, case, warnings)

    summary = {
        "case_id": case_identifier(case),
        "input_versions": {
            "case_json": {"path": str(case_path), "sha256": case_hash},
            "task_md": {"path": str(task_path), "sha256": task_hash},
            "input_inventory": public_inventory,
        },
        "task_constraints": {
            "source_file": "task.md",
            "text": task_text,
            "note": "Verbatim task.md copy for the Agent; no constraints are automatically inferred.",
        },
        "material_role_candidates": _material_roles(public_inventory),
        "text_extraction": {"character_limit": MAX_TEXT_CHARS, "truncated": text_truncated},
        "counts": {
            "text_sources": len(text_sources),
            "evidence_candidates": len(evidence),
            "data_profiles": len(profiles),
            "figure_sources": len(figures),
        },
        "plan": plan,
        "warnings": warnings.items,
        "recommended_next_steps": [
            "候选不是科学判断；编辑源必须由task.md和实际文件显式确认。",
            "Agent必须按source_file与locator回读保存文本的上下文后，才可采用或舍弃evidence candidate。",
            "Agent应核对data_profiles、figure_sources及output_contract，再由人工确认不确定项；不得自动选择编辑目标。",
        ],
        "evidence_review_requirement": "Agent必须回读上下文；候选不是科学判断。",
    }
    write_json(work_dir / "summary.json", summary)
    return summary


def _result_artifacts(work_dir: Path, summary_path: Path) -> List[Dict[str, Any]]:
    artifacts = []
    for name in (
        "input_inventory.json",
        "text_sources.json",
        "evidence_candidates.json",
        "data_profiles.json",
        "figure_sources.json",
        "summary.json",
    ):
        path = summary_path if name == "summary.json" else work_dir / name
        if path.is_file():
            try:
                artifacts.append({"path": str(path), "bytes": path.stat().st_size, "sha256": sha256_file(path)})
            except OSError:
                artifacts.append({"path": str(path), "bytes": None, "sha256": None})
    return artifacts


def prepare(args: argparse.Namespace) -> int:
    output_dir = Path(args.output).expanduser()
    work_dir = Path(args.work).expanduser()
    output_dir.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)

    # The case read is the sole prerequisite for the required immediate stub.
    case: Dict[str, Any] = {}
    startup_error = None
    try:
        loaded_case = read_json(Path(args.case).expanduser())
        if not isinstance(loaded_case, dict):
            raise ValueError("case.json root must be an object")
        case = loaded_case
    except Exception as exc:
        startup_error = _error_text(exc)
    result_path = output_dir / "result.json"
    result = base_result(case, status="partial", reason="Material preparation has not completed.")
    write_json(result_path, result)
    # A new preparation supersedes previous final artifacts.  Leaving an old
    # success report beside the new stub would create a mixed, misleading state
    # if the Agent is interrupted before run_case completes.
    for name in (
        "figure.svg", "figure.png", "figure.pdf", "figure_gray.png", "preview_pdf.png",
        "checks.json", "export_report.json", "spec.json", "change_records.json",
        "content_map.json", "run_record.json", "result.md",
    ):
        stale = output_dir / name
        if stale.is_file():
            stale.unlink()

    # Only after the durable stub exists may any task/input/spec I/O begin.
    warnings = Warnings()
    if startup_error:
        warnings.add("case.json could not be parsed: {}".format(startup_error))
    summary: Optional[Dict[str, Any]] = None
    try:
        if not startup_error:
            summary = _write_artifacts(
                case,
                Path(args.case).expanduser(),
                Path(args.input).expanduser(),
                output_dir,
                work_dir,
                args.spec,
                warnings,
            )
        else:
            write_json(work_dir / "summary.json", {
                "case_id": case_identifier(case),
                "input_versions": {},
                "task_constraints": {"source_file": "task.md", "text": "", "note": "Unavailable after case parse failure."},
                "material_role_candidates": [],
                "warnings": warnings.items,
                "recommended_next_steps": ["候选不是科学判断；编辑源必须由task.md和实际文件显式确认。"],
            })
    except Exception as exc:
        warnings.add("Material preparation stopped with an error: {}".format(_error_text(exc)))
        # Preserve any already written summary, but ensure failed early runs also
        # leave a machine-readable explanation.
        try:
            write_json(work_dir / "summary.json", {
                "case_id": case_identifier(case),
                "input_versions": summary.get("input_versions", {}) if summary else {},
                "task_constraints": summary.get("task_constraints", {}) if summary else {
                    "source_file": "task.md", "text": "", "note": "Unavailable because preparation failed."
                },
                "material_role_candidates": summary.get("material_role_candidates", []) if summary else [],
                "warnings": warnings.items,
                "recommended_next_steps": ["候选不是科学判断；编辑源必须由task.md和实际文件显式确认。"],
            })
        except Exception:
            pass

    success = not warnings.items
    # Preparation alone never constitutes a completed graphical abstract.  Keep
    # the durable result partial even when every input parsed cleanly.
    result["status"] = "partial"
    result["status_reason"] = (
        "Material parsing completed, but no reviewed figure has been built; candidates still require scientific review."
        if success else "Material parsing is partial and no reviewed figure has been built; resolve warnings before treating the inputs as complete."
    )
    result["uncertainties"] = list(warnings.items)
    result["exceptions"] = [] if success else list(warnings.items)
    if summary:
        result["sources"] = [
            {"source_file": item["file"], "sha256": item["sha256"]}
            for item in summary.get("input_versions", {}).get("input_inventory", {}).get("files", [])
            if item.get("processed")
        ]
    result["artifacts"] = _result_artifacts(work_dir, work_dir / "summary.json")
    write_json(result_path, result)
    if not success:
        sys.stderr.write("Material preparation partial: {} warning(s); see {}.\n".format(len(warnings.items), result_path))
        return 2
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--case", required=True, help="case.json output-contract input")
    parser.add_argument("--input", required=True, help="directory containing task.md and source files")
    parser.add_argument("--work", required=True, help="directory for parsing artifacts")
    parser.add_argument("--output", required=True, help="directory for result.json")
    parser.add_argument("--spec", help="optional plan template path; an existing file is never overwritten")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        return prepare(args)
    except Exception as exc:
        # Directory/permission failures can preclude even a stub; report honestly.
        sys.stderr.write("prepare.py failed: {}\n".format(_error_text(exc)))
        return 1


if __name__ == "__main__":
    sys.exit(main())
