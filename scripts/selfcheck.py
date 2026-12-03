#!/usr/bin/env python3
"""Synthetic end-to-end regression checks for the graphical-abstract scripts.

All cases, expected values, and inputs are generated beneath one temporary
Directory.  No formal case or pre-rendered answer is used, nothing is installed,
and no benchmark is run.  Positive exports use the real installed backends.
Only checks G and J deliberately hide backends to verify honest failure reporting.
"""
from __future__ import annotations

import sys

# Importing the public modules must not create __pycache__ beside this test.
sys.dont_write_bytecode = True

import argparse
import base64
import contextlib
import copy
import hashlib
import json
import os
from pathlib import Path
import struct
import tempfile
import traceback
import xml.etree.ElementTree as ET
import zlib
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import prepare as prepare_module
import render as render_module
import run_case as run_case_module
import export_svg as export_module

CHROME_PATH = Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe")
ROLES = ("problem", "method", "result", "conclusion")


class CheckFailed(AssertionError):
    pass


def require(condition: Any, message: str) -> None:
    if not condition:
        raise CheckFailed(message)


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def png_dimensions(path: Path) -> Tuple[int, int]:
    with path.open("rb") as handle:
        header = handle.read(24)
    require(
        len(header) == 24
        and header[:8] == b"\x89PNG\r\n\x1a\n"
        and header[12:16] == b"IHDR",
        "Invalid PNG signature/IHDR: {}".format(path),
    )
    return struct.unpack(">II", header[16:24])


def pdf_page_count(path: Path) -> int:
    require(path.is_file() and path.stat().st_size > 0, "PDF is missing/empty")
    with path.open("rb") as handle:
        require(handle.read(5) == b"%PDF-", "PDF has no %PDF- header")
    errors = []
    try:
        import fitz  # type: ignore

        with fitz.open(str(path)) as document:
            return int(document.page_count)
    except Exception as exc:
        errors.append("PyMuPDF: {}: {}".format(type(exc).__name__, exc))
    try:
        from pypdf import PdfReader  # type: ignore

        return len(PdfReader(str(path)).pages)
    except Exception as exc:
        errors.append("pypdf: {}: {}".format(type(exc).__name__, exc))
    raise CheckFailed("No available real PDF page counter: " + " | ".join(errors))


def assert_png_nonblank(path: Path, report: Mapping[str, Any]) -> None:
    require(path.is_file() and path.stat().st_size > 0, "PNG is missing/empty")
    nonwhite: Optional[float] = None
    try:
        from PIL import Image, ImageChops  # type: ignore

        with Image.open(str(path)) as image:
            image.load()
            rgb = image.convert("RGB")
            white = Image.new("RGB", rgb.size, (255, 255, 255))
            require(
                ImageChops.difference(rgb, white).getbbox() is not None,
                "Pillow decoded the PNG but every pixel is white",
            )
            return
    except ImportError:
        pass
    except CheckFailed:
        raise
    except Exception as exc:
        errors = "Pillow inspection failed: {}: {}".format(type(exc).__name__, exc)
    else:
        errors = "Pillow is unavailable"
    formats = report.get("formats", {}) if isinstance(report, Mapping) else {}
    png_report = formats.get("png", {}) if isinstance(formats, Mapping) else {}
    actual = png_report.get("actual", {}) if isinstance(png_report, Mapping) else {}
    if isinstance(actual, Mapping) and isinstance(actual.get("nonwhite_ratio"), (int, float)):
        nonwhite = float(actual["nonwhite_ratio"])
    require(
        nonwhite is not None and nonwhite > 0,
        "Non-blank PNG could not be independently established ({}); report nonwhite_ratio={!r}".format(
            errors, nonwhite
        ),
    )


def local_name(tag: Any) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def svg_by_id(path: Path) -> Tuple[ET.Element, Dict[str, List[ET.Element]]]:
    root = ET.parse(str(path)).getroot()
    found: Dict[str, List[ET.Element]] = {}
    for element in root.iter():
        identifier = element.get("id")
        if identifier:
            found.setdefault(identifier, []).append(element)
    return root, found


def abstract_material(input_dir: Path) -> Dict[str, Any]:
    input_dir.mkdir(parents=True, exist_ok=True)
    paragraphs = [
        "Objective: This synthetic study tests how activator A and inhibitor B change reporter activity.",
        "Methods: The synthetic assay applied activator A or inhibitor B before measuring reporter activity in three repeated wells.",
        "Results: Activator A increased mean reporter activity from 10 to 18 arbitrary units compared with the synthetic control.",
        "Results: Inhibitor B reduced reporter activity in separate synthetic wells.",
        "Conclusion: The activation link for activator A is putative and requires independent confirmation.",
    ]
    (input_dir / "paper.md").write_text(
        "\n\n".join(paragraphs) + "\n", encoding="utf-8", newline="\n"
    )
    (input_dir / "task.md").write_text(
        "Synthetic selfcheck only: build an evidence-bound four-role abstract; no benchmark.\n",
        encoding="utf-8",
        newline="\n",
    )
    rows = [
        "condition,group,activity",
        "Reporter,Control,10",
        "Reporter,Control,11",
        "Reporter,Control,9",
        "Reporter,Treated,16",
        "Reporter,Treated,18",
        "Reporter,Treated,20",
    ]
    (input_dir / "measurements.csv").write_text(
        "\n".join(rows) + "\n", encoding="utf-8", newline="\n"
    )
    evidence = {
        "E_OBJ": {"source_file": "paper.md", "locator": "paragraph 1", "quote": paragraphs[0]},
        "E_METHOD": {"source_file": "paper.md", "locator": "paragraph 2", "quote": paragraphs[1]},
        "E_RESULT": {"source_file": "paper.md", "locator": "paragraph 3", "quote": paragraphs[2]},
        "E_B_RESULT": {"source_file": "paper.md", "locator": "paragraph 4", "quote": paragraphs[3]},
        "E_CONCLUSION": {"source_file": "paper.md", "locator": "paragraph 5", "quote": paragraphs[4]},
    }
    return evidence


def default_canvas() -> Dict[str, Any]:
    return {
        "width": 1600,
        "height": 900,
        "dpi": 300,
        "font_family": "Arial",
        "exports": ["png", "pdf"],
    }


def abstract_spec(input_dir: Path) -> Dict[str, Any]:
    evidence = abstract_material(input_dir)
    return {
        "schema_version": "source-bound-ga/3.0",
        "case_id": "synthetic-selfcheck-abstract",
        "mode": "abstract",
        "canvas": default_canvas(),
        "layout": "hero",
        "narrative": {
            "problem": {"text": "Test synthetic reporter regulation.", "eid": "E_OBJ"},
            "method": {"text": "Apply activator A or inhibitor B.", "eid": "E_METHOD"},
            "result": {"text": "Three repeats give mean and standard error.", "eid": "E_RESULT"},
            "conclusion": {"text": "The putative link needs confirmation.", "eid": "E_CONCLUSION"},
        },
        "panels": [
            {
                "id": "question",
                "role": "problem",
                "kind": "text",
                "title": "",
                "items": [{"text": "Synthetic reporter regulation", "eid": "E_OBJ"}],
            },
            {
                "id": "pathway",
                "role": "method",
                "kind": "mechanism",
                "title": "Synthetic mechanism",
                "eid": "E_METHOD",
                "nodes": [
                    {"id": "activator", "label": "A", "kind": "molecule", "eid": "E_METHOD", "rank": 0},
                    {"id": "inhibitor", "label": "B", "kind": "molecule", "eid": "E_METHOD", "rank": 0},
                    {"id": "reporter", "label": "Reporter", "kind": "process", "eid": "E_METHOD", "rank": 1},
                ],
                "edges": [
                    {
                        "id": "activation",
                        "source": "activator",
                        "target": "reporter",
                        "relation": "activates",
                        "putative": True,
                        "eid": "E_CONCLUSION",
                    },
                    {
                        "id": "inhibition",
                        "source": "inhibitor",
                        "target": "reporter",
                        "relation": "inhibits",
                        "putative": False,
                        "eid": "E_B_RESULT",
                    },
                ],
            },
            {
                "id": "activity-chart",
                "role": "result",
                "kind": "chart",
                "title": "Reporter activity",
                "eid": "E_RESULT",
                "chart": {
                    "type": "bar",
                    "x_label": "Condition",
                    "y_label": "Reporter activity",
                    "unit": "a.u.",
                    "show_values": True,
                    "data": {
                        "file": "measurements.csv",
                        "x_column": "condition",
                        "y_column": "activity",
                        "group_column": "group",
                        "filters": [],
                        "aggregation": "mean",
                        "error": {"kind": "se"},
                    },
                },
            },
            {
                "id": "interpretation",
                "role": "conclusion",
                "kind": "text",
                "title": "",
                "items": [{"text": "Independent confirmation required", "eid": "E_CONCLUSION"}],
            },
        ],
        "evidence": evidence,
        "edit": {},
        "contract_values": {},
        "uncertainties": [],
        "human_confirm": [],
    }


def standard_case(case_id: str) -> Dict[str, Any]:
    return {
        "case_id": case_id,
        "output_contract": {
            "editable_source": {"required": True},
            "export_artifact": {"required": True},
            "content_map": {"required": True},
            "compliance_checks": {"required": True},
            "sources": {"required": True},
            "evidence": {"required": True},
            "uncertainties": {"required": False},
        },
    }


def error_excerpt(result: Mapping[str, Any]) -> str:
    checks = result.get("checks", {}) if isinstance(result, Mapping) else {}
    errors = checks.get("errors", []) if isinstance(checks, Mapping) else []
    messages = [
        "{}: {}".format(item.get("code"), item.get("message"))
        for item in errors
        if isinstance(item, Mapping)
    ]
    report = result.get("export_report", {}) if isinstance(result, Mapping) else {}
    formats = report.get("formats", {}) if isinstance(report, Mapping) else {}
    for fmt, item in formats.items() if isinstance(formats, Mapping) else []:
        if isinstance(item, Mapping) and item.get("error"):
            messages.append("export {}: {}".format(fmt, item.get("error")))
    return " | ".join(messages[:12]) or str(result.get("status_reason", "no result details"))


def record_backends(label: str, result: Mapping[str, Any], observations: List[str]) -> None:
    report = result.get("export_report", {})
    formats = report.get("formats", {}) if isinstance(report, Mapping) else {}
    pieces = []
    if isinstance(formats, Mapping):
        for fmt in sorted(formats):
            item = formats[fmt]
            if not isinstance(item, Mapping):
                continue
            backend = item.get("backend")
            attempts = item.get("attempts", [])
            attempted = [
                "{}{}".format(
                    attempt.get("backend"),
                    ":rc={}".format(attempt.get("returncode")) if "returncode" in attempt else "",
                )
                for attempt in attempts
                if isinstance(attempt, Mapping) and attempt.get("backend")
            ]
            pieces.append(
                "{}={} success={} attempts=[{}]".format(
                    fmt,
                    backend if backend is not None else "NONE",
                    item.get("success"),
                    ",".join(attempted),
                )
            )
    if pieces:
        observations.append(label + ": " + "; ".join(pieces))


def prepare_and_run(
    case_root: Path,
    input_dir: Path,
    spec: Mapping[str, Any],
    case: Mapping[str, Any],
    label: str,
    observations: List[str],
    timeout_seconds: float = 300.0,
) -> Tuple[int, Dict[str, Any], Dict[str, Any]]:
    case_root.mkdir(parents=True, exist_ok=True)
    case_path = case_root / "case.json"
    spec_path = case_root / "spec.json"
    work_dir = case_root / "work"
    output_dir = case_root / "output"
    write_json(case_path, case)
    write_json(spec_path, spec)
    prepare_code = prepare_module.prepare(
        argparse.Namespace(
            case=str(case_path),
            input=str(input_dir),
            work=str(work_dir),
            output=str(output_dir),
            spec=str(spec_path),
        )
    )
    require(prepare_code == 0, "{} prepare returned {}; result={}".format(label, prepare_code, output_dir / "result.json"))
    run_code = run_case_module.run_case(
        argparse.Namespace(
            case=str(case_path),
            input=str(input_dir),
            work=str(work_dir),
            output=str(output_dir),
            spec=str(spec_path),
            timeout_seconds=timeout_seconds,
        )
    )
    result_path = output_dir / "result.json"
    require(result_path.is_file(), "{} did not leave a durable result.json".format(label))
    result = read_json(result_path)
    require(isinstance(result, dict), "{} result.json is not an object".format(label))
    record_backends(label, result, observations)
    return run_code, result, {
        "case": case_path,
        "spec": spec_path,
        "work": work_dir,
        "output": output_dir,
        "figure": work_dir / "figure",
    }


def run_abstract_variant(
    root: Path,
    label: str,
    observations: List[str],
    mutate: Optional[Callable[[Dict[str, Any]], None]] = None,
    case_mutate: Optional[Callable[[Dict[str, Any]], None]] = None,
    spec_override: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Tuple[int, Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
    case_root = root / label
    spec = abstract_spec(case_root / "input")
    if mutate:
        mutate(spec)
    case = standard_case("synthetic-" + label)
    if case_mutate:
        case_mutate(case)
    spec["case_id"] = case["case_id"]
    # Deliberate schema/identity regressions may override the automatic valid
    # synchronization immediately before the case is persisted and executed.
    if spec_override:
        spec_override(spec)
    code, result, paths = prepare_and_run(case_root, case_root / "input", spec, case, label, observations)
    return code, result, paths, spec


def checks_by_code(result: Mapping[str, Any]) -> Dict[str, List[Mapping[str, Any]]]:
    output: Dict[str, List[Mapping[str, Any]]] = {}
    checks = result.get("checks", {})
    # Missing units are force-partial warnings; schema/source failures are
    # errors.  Regression assertions must inspect both public audit channels.
    findings: List[Any] = []
    if isinstance(checks, Mapping):
        findings.extend(checks.get("errors", []))
        findings.extend(checks.get("warnings", []))
    for item in findings:
        if isinstance(item, Mapping):
            output.setdefault(str(item.get("code")), []).append(item)
    return output


def assert_success_artifacts(
    label: str,
    code: int,
    result: Mapping[str, Any],
    paths: Mapping[str, Path],
    expected_canvas: Tuple[int, int, int],
    expected_formats: Sequence[str],
) -> None:
    require(code == 0, "{} run_case returned {}; {}".format(label, code, error_excerpt(result)))
    require(result.get("status") == "success", "{} status={}: {}".format(label, result.get("status"), error_excerpt(result)))
    require(result.get("exceptions") == [], "{} success contains exceptions".format(label))
    output = paths["output"]
    width, height, dpi = expected_canvas
    svg_path = output / "figure.svg"
    root, _ = svg_by_id(svg_path)
    require(root.get("width") == str(width) and root.get("height") == str(height), "{} SVG canvas mismatch".format(label))
    require(root.get("viewBox") == "0 0 {} {}".format(width, height), "{} SVG viewBox mismatch".format(label))
    report = result.get("export_report", {})
    require(report.get("success") is True, "{} exporter did not report success".format(label))
    target = report.get("target_pixels", {})
    expected_pixels = (round(width * dpi / 96.0), round(height * dpi / 96.0))
    require(
        (target.get("width"), target.get("height")) == expected_pixels,
        "{} target pixels {} != {}".format(label, target, expected_pixels),
    )
    for fmt in expected_formats:
        item = report.get("formats", {}).get(fmt)
        require(isinstance(item, Mapping) and item.get("success") is True, "{} {} export failed".format(label, fmt))
        artifact = output / ("figure." + fmt)
        require(artifact.is_file() and artifact.stat().st_size > 0, "{} {} is empty".format(label, fmt))
        if fmt == "png":
            require(png_dimensions(artifact) == expected_pixels, "{} actual PNG pixels differ from {} DPI target".format(label, dpi))
            assert_png_nonblank(artifact, report)
        elif fmt == "pdf":
            require(pdf_page_count(artifact) == 1, "{} PDF is not exactly one page".format(label))


def test_a(root: Path, observations: List[str]) -> str:
    require(CHROME_PATH.is_file(), "Declared real Chrome executable is absent: {}".format(CHROME_PATH))
    code, result, paths, _ = run_abstract_variant(root, "A-positive", observations)
    output = paths["output"]
    svg_path = output / "figure.svg"
    svg_root, ids = svg_by_id(svg_path)
    texts = [element for element in svg_root.iter() if local_name(element.tag) == "text"]
    require(texts, "A final SVG contains no text elements")
    content = read_json(output / "content_map.json")
    entries = content.get("entries", [])
    require(entries, "A content map is empty")
    for entry in entries:
        identifier = entry.get("svg_id")
        require(isinstance(identifier, str) and len(ids.get(identifier, [])) == 1, "A content id is not unique in SVG: {!r}".format(identifier))
    for narrative_id in ("narrative-problem", "narrative-method", "narrative-result", "narrative-conclusion"):
        require(narrative_id in ids, "A four-role narrative id missing: " + narrative_id)
    activation = ids["edge-pathway-activation"][0]
    inhibition = ids["edge-pathway-inhibition"][0]
    activation_line = next(item for item in activation.iter() if local_name(item.tag) == "line")
    inhibition_line = next(item for item in inhibition.iter() if local_name(item.tag) == "line")
    require(any(item.get("data-terminal") == "arrow" for item in activation.iter()), "A explicit activation arrow geometry missing")
    require(any(item.get("data-terminal") == "inhibition" for item in inhibition.iter()), "A explicit inhibition bar geometry missing")
    require(activation_line.get("stroke-dasharray"), "A putative activation edge is not dashed")
    require(not inhibition_line.get("stroke-dasharray"), "A established inhibition unexpectedly dashed")
    resolved_document = read_json(paths["figure"] / "resolved_charts.json")
    resolution = resolved_document["activity-chart"]["resolution"]
    require(resolution["categories"] == ["Reporter"], "A chart explicit category binding mismatch")
    require([series["name"] for series in resolution["series"]] == ["Control", "Treated"], "A chart groups mismatch")
    require([series["values"] for series in resolution["series"]] == [[10.0], [18.0]], "A mean values are not 10 and 18")
    require(all(len(series["errors"]) == 1 and series["errors"][0] > 0 for series in resolution["series"]), "A SE errors missing")
    row_map = resolution["row_map"]
    require(len(row_map) == 2, "A expected two aggregated group/category row_map entries")
    for row in row_map:
        require(row["n"] == 3 and len(row["raw_values"]) == 3 and len(row["source_rows"]) == 3, "A replicate provenance is not three per group")
        require(row["aggregation"] == "mean", "A row_map does not record mean")
        require("sample standard deviation / sqrt(n)" in row["error_formula"], "A row_map does not record SE formula")
    require(resolution.get("error_kind") == "se", "A chart error_kind is not se")
    chart_entries = [entry for entry in entries if entry.get("type") == "chart_value"]
    require(len(chart_entries) == 2 and all("row_map" in entry for entry in chart_entries), "A chart content ids lack row_map")
    reproduction = result.get("reproducibility", {})
    require(reproduction.get("second_render_attempted") is True and reproduction.get("byte_identical") is True, "A second SVG was not byte-identical")
    second_svg = paths["work"] / "repro" / "figure" / "figure.svg"
    require(second_svg.read_bytes() == svg_path.read_bytes(), "A delivered and independently repeated SVG bytes differ")
    # Validate all vector/data invariants above even if this environment cannot
    # complete real browser exports; then enforce the success/export contract.
    assert_success_artifacts("A", code, result, paths, (1600, 900, 300), ("png", "pdf"))
    required_artifacts = {
        "figure.svg", "figure.png", "figure.pdf", "content_map.json", "checks.json",
        "export_report.json", "spec.json", "change_records.json", "run_record.json",
    }
    artifact_records = {item["path"]: item for item in result.get("artifacts", [])}
    for name in sorted(required_artifacts):
        require(name in artifact_records, "A artifact hash record missing: " + name)
        path = output / name
        record = artifact_records[name]
        require(path.stat().st_size == record["bytes"] > 0, "A artifact byte count mismatch: " + name)
        require(sha256_file(path) == record["sha256"], "A artifact SHA256 mismatch: " + name)
    report = result["export_report"]
    return "four roles; mean+SE n=3/group; PNG/PDF backends={}".format(report.get("backend"))


def test_b(root: Path, observations: List[str]) -> str:
    def canvas(spec: Dict[str, Any]) -> None:
        spec["canvas"].update({"width": 1200, "height": 760, "dpi": 300})

    code, result, paths, _ = run_abstract_variant(root, "B-canvas", observations, mutate=canvas)
    svg_root, _ = svg_by_id(paths["output"] / "figure.svg")
    require((svg_root.get("width"), svg_root.get("height"), svg_root.get("viewBox")) == ("1200", "760", "0 0 1200 760"), "B SVG canvas/viewBox mismatch")
    assert_success_artifacts("B", code, result, paths, (1200, 760, 300), ("png", "pdf"))
    actual = png_dimensions(paths["output"] / "figure.png")
    require(actual == (3750, 2375), "B expected 3750x2375 actual pixels, got {}".format(actual))
    return "1200x760 CSS px at 300 dpi; actual PNG {}x{}; backends={}".format(*actual, result["export_report"].get("backend"))


def test_c_missing_unit(root: Path, observations: List[str]) -> str:
    def mutate(spec: Dict[str, Any]) -> None:
        spec["canvas"].update({"dpi": 72, "exports": ["png"]})
        chart = next(panel for panel in spec["panels"] if panel["id"] == "activity-chart")["chart"]
        chart["unit"] = ""

    code, result, paths, _ = run_abstract_variant(root, "C1-missing-unit", observations, mutate=mutate)
    require(code == 2 and result.get("status") == "partial", "C1 expected partial, got code={} status={}: {}".format(code, result.get("status"), error_excerpt(result)))
    require("chart_unit_missing" in checks_by_code(result), "C1 lacks chart_unit_missing audit")
    require((paths["output"] / "figure.svg").is_file(), "C1 did not retain partial SVG")
    return "missing unit stays partial with chart_unit_missing"


def test_c_duplicate_none(root: Path, observations: List[str]) -> str:
    def mutate(spec: Dict[str, Any]) -> None:
        spec["canvas"].update({"dpi": 72, "exports": ["png"]})
        chart = next(panel for panel in spec["panels"] if panel["id"] == "activity-chart")["chart"]
        chart["data"]["aggregation"] = "none"
        chart["data"]["error"] = {"kind": "none"}

    code, result, _, _ = run_abstract_variant(root, "C2-duplicate-none", observations, mutate=mutate)
    require(code in (1, 2) and result.get("status") in ("failed", "partial"), "C2 duplicate aggregation=none was not rejected")
    excerpt = error_excerpt(result)
    require("aggregation='none' found duplicate" in excerpt, "C2 lacks explicit duplicate-cell error: " + excerpt)
    require(result.get("status") != "success", "C2 cannot report success")
    return "duplicate cells with aggregation=none rejected as {}".format(result.get("status"))


def test_c_bad_eid(root: Path, observations: List[str]) -> str:
    def mutate(spec: Dict[str, Any]) -> None:
        spec["canvas"].update({"dpi": 72, "exports": ["png"]})
        spec["narrative"]["problem"]["eid"] = "E_DOES_NOT_EXIST"

    code, result, _, _ = run_abstract_variant(root, "C3-bad-eid", observations, mutate=mutate)
    require(code in (1, 2) and result.get("status") in ("failed", "partial"), "C3 bad eid not failed/partial")
    require("scientific_eid_unknown" in checks_by_code(result), "C3 lacks scientific_eid_unknown")
    require(result.get("status") != "success", "C3 cannot report success")
    return "unknown evidence eid rejected as {}".format(result.get("status"))


def test_c_bad_quote(root: Path, observations: List[str]) -> str:
    def mutate(spec: Dict[str, Any]) -> None:
        spec["canvas"].update({"dpi": 72, "exports": ["png"]})
        spec["evidence"]["E_OBJ"]["quote"] = "This sentence is deliberately absent from the synthetic source paper."

    code, result, _, _ = run_abstract_variant(root, "C4-bad-quote", observations, mutate=mutate)
    require(code in (1, 2) and result.get("status") in ("failed", "partial"), "C4 bad source quote not failed/partial")
    require("evidence_quote_mismatch" in checks_by_code(result), "C4 lacks evidence_quote_mismatch")
    require(result.get("status") != "success", "C4 cannot report success")
    return "source quote mismatch rejected as {}".format(result.get("status"))


def test_c_unknown_contract(root: Path, observations: List[str]) -> str:
    def mutate(spec: Dict[str, Any]) -> None:
        spec["canvas"].update({"dpi": 72, "exports": ["png"]})

    def case_mutate(case: Dict[str, Any]) -> None:
        case["output_contract"]["unknown_synthetic_field"] = {"required": True}

    code, result, _, _ = run_abstract_variant(
        root, "C5-unknown-contract", observations, mutate=mutate, case_mutate=case_mutate
    )
    require(code == 2 and result.get("status") == "partial", "C5 unknown output_contract must be partial, got {} / {}".format(code, result.get("status")))
    codes = checks_by_code(result)
    require("unknown_output_contract_field" in codes and "required_contract_field_empty" in codes, "C5 unknown contract findings missing")
    require(result.get("result", {}).get("unknown_synthetic_field") is None, "C5 unknown contract value was fabricated")
    require(result.get("status") != "success", "C5 cannot report success")
    return "unknown required contract field is null and partial"


def test_c_truncation(root: Path, observations: List[str]) -> str:
    full_text = "Synthetic conclusion: " + ("evidence bounded wording " * 600)

    def mutate(spec: Dict[str, Any]) -> None:
        spec["canvas"].update({"dpi": 72, "exports": ["png"]})
        spec["title"] = {"text": full_text, "eid": "E_CONCLUSION"}

    code, result, paths, _ = run_abstract_variant(root, "C6-truncation", observations, mutate=mutate)
    require(code == 2 and result.get("status") == "partial", "C6 truncation must be partial, got {} / {}: {}".format(code, result.get("status"), error_excerpt(result)))
    require("svg_text_truncated" in checks_by_code(result), "C6 truncation audit missing")
    _, ids = svg_by_id(paths["output"] / "figure.svg")
    title = ids.get("figure-title", [])
    require(len(title) == 1 and title[0].get("data-full-text") == full_text, "C6 figure-title did not preserve exact data-full-text")
    layout = read_json(paths["figure"] / "layout.json")
    require(any(item.get("element_id") == "figure-title" for item in layout.get("truncated", [])), "C6 truncated layout record missing")
    return "long text partial; exact full text retained in data-full-text"


def canonical_element(element: ET.Element) -> Any:
    return {
        "tag": element.tag,
        "attributes": sorted(element.attrib.items()),
        "text": element.text,
        "children": [canonical_element(child) for child in list(element)],
        "tail": element.tail,
    }


def edit_spec(input_dir: Path) -> Dict[str, Any]:
    input_dir.mkdir(parents=True, exist_ok=True)
    source = """<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" width="320" height="200" viewBox="0 0 320 200">
  <style id="style-original">.original { fill: #123456; stroke: #222222; }</style>
  <defs id="defs-original">
    <marker id="arrow-original" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto">
      <path id="marker-shape" d="M 0 0 L 10 5 L 0 10 z" fill="#123456" />
    </marker>
  </defs>
  <g id="group-original" style="opacity:0.9">
    <text id="text-target" x="5" y="20"><tspan id="span-target" style="font-weight:bold">Before</tspan></text>
    <rect id="fill-target" class="original" x="5" y="30" width="30" height="20" />
    <line id="line-target" x1="5" y1="80" x2="100" y2="80" stroke="#123456" marker-end="url(#arrow-original)" />
    <rect id="move-target" x="150" y="40" width="20" height="20" fill="#009E73" transform="translate(1 2)" />
    <text id="untouched-text" x="5" y="130" style="font-style:italic">Keep</text>
    <rect id="untouched-shape" x="150" y="100" width="50" height="40" style="fill:#abcdef;stroke:#111111" />
  </g>
</svg>
"""
    (input_dir / "source.svg").write_text(source, encoding="utf-8", newline="\n")
    return {
        "schema_version": "source-bound-ga/3.0",
        "case_id": "synthetic-svg-preservation",
        "mode": "edit",
        "canvas": default_canvas(),
        "edit": {
            "source_file": "source.svg",
            "operations": [
                {"type": "set_text", "target": "text-target", "text": "After", "reason": "synthetic set_text"},
                {"type": "set_fill", "target": "fill-target", "value": "#ff0000", "reason": "synthetic set_fill"},
                {"type": "set_marker", "target": "line-target", "marker": "arrow-original", "position": "marker-start", "reason": "synthetic set_marker"},
                {"type": "move", "target": "move-target", "dx": 7, "dy": -3, "reason": "synthetic move"},
            ],
            "overlays": [],
        },
        "evidence": {},
        "contract_values": {},
        "uncertainties": [],
        "human_confirm": [],
    }


def test_d(root: Path, observations: List[str]) -> str:
    del observations  # SVG-only check intentionally performs no raster/PDF export.
    case_root = root / "D-svg-edit"
    input_dir = case_root / "input"
    spec = edit_spec(input_dir)
    build = render_module.build_figure(spec, str(input_dir), str(case_root / "work-one"))
    svg_path = Path(build["svg"])
    _, after = svg_by_id(svg_path)
    source_root, before = svg_by_id(input_dir / "source.svg")
    del source_root
    require("".join(after["text-target"][0].itertext()) == "After", "D set_text target did not change")
    require(after["fill-target"][0].get("fill") == "#ff0000", "D set_fill target did not change")
    require("fill:#ff0000 !important" in after["fill-target"][0].get("style", ""), "D set_fill did not override source class/style")
    require(after["line-target"][0].get("marker-start") == "url(#arrow-original)", "D set_marker target did not change")
    require(after["line-target"][0].get("marker-end") == "url(#arrow-original)", "D set_marker overwrote unrelated marker-end")
    require(after["move-target"][0].get("transform") == "translate(1 2) translate(7 -3)", "D move did not append target transform")
    for identifier in ("untouched-text", "untouched-shape", "style-original", "arrow-original", "marker-shape", "defs-original"):
        require(
            canonical_element(before[identifier][0]) == canonical_element(after[identifier][0]),
            "D non-target canonical XML changed: " + identifier,
        )
    preservation = build["layout"]["preservation"]
    require(preservation["violation_count"] == 0, "D preservation reported violations")
    operation_records = [item for item in build["change_records"] if "operation_index" in item]
    require(len(operation_records) == 4, "D operation records overwrote one another")
    require([item["operation_index"] for item in operation_records] == [0, 1, 2, 3], "D operation indices missing/reordered")
    require([item["operation"] for item in operation_records] == ["set_text", "set_fill", "set_marker", "move"], "D operation type records mismatch")
    require(all(item.get("before_xml_sha256") and item.get("after_xml_sha256") for item in operation_records), "D before/after semantic hashes missing")
    require(all(item["before_xml_sha256"] != item["after_xml_sha256"] for item in operation_records), "D an operation has unchanged target hash")
    delete_spec = copy.deepcopy(spec)
    delete_spec["edit"]["operations"] = [{"type": "delete", "target": "untouched-shape", "reason": "must be denied"}]
    denied = False
    try:
        render_module.build_figure(delete_spec, str(input_dir), str(case_root / "work-delete"))
    except ValueError as exc:
        denied = "allow_delete=true" in str(exc)
    require(denied, "D unauthorized delete was not explicitly rejected")
    require(not (case_root / "work-delete" / "figure" / "figure.svg").exists(), "D denied delete produced an SVG")
    return "four edits preserved non-target canonical XML; unauthorized delete denied"


def make_png(width: int = 32, height: int = 24) -> bytes:
    def chunk(kind: bytes, payload: bytes) -> bytes:
        return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF)

    rows = []
    for y in range(height):
        row = bytearray([0])
        for x in range(width):
            if 4 <= x < 20 and 4 <= y < 18:
                row.extend((20, 110, 180))
            else:
                row.extend((245, 245, 245))
        rows.append(bytes(row))
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(b"".join(rows))) + chunk(b"IEND", b"")


def test_e(root: Path, observations: List[str]) -> str:
    case_root = root / "E-png-overlay"
    input_dir = case_root / "input"
    input_dir.mkdir(parents=True, exist_ok=True)
    payload = make_png()
    (input_dir / "source.png").write_bytes(payload)
    quote = "The synthetic overlay marks the region of interest."
    (input_dir / "paper.md").write_text(quote + "\n", encoding="utf-8", newline="\n")
    (input_dir / "task.md").write_text("Synthetic PNG overlay selfcheck; preserve original bytes.\n", encoding="utf-8", newline="\n")
    spec = {
        "schema_version": "source-bound-ga/3.0",
        "case_id": "synthetic-E-png-overlay",
        "mode": "edit",
        "canvas": {"width": 1600, "height": 900, "dpi": 300, "font_family": "Arial", "exports": ["png"]},
        "edit": {
            "source_file": "source.png",
            "operations": [],
            "overlays": [
                {
                    "id": "roi-overlay",
                    "type": "label",
                    "text": "ROI",
                    "x": 2,
                    "y": 2,
                    "width": 28,
                    "height": 10,
                    "font_size": 11,
                    "fill": "#D55E00",
                    "eid": "E_OVERLAY",
                }
            ],
        },
        "evidence": {"E_OVERLAY": {"source_file": "paper.md", "locator": "paragraph 1", "quote": quote}},
        "contract_values": {},
        "uncertainties": [],
        "human_confirm": [],
    }
    code, result, paths = prepare_and_run(
        case_root, input_dir, spec, standard_case("synthetic-E-png-overlay"), "E-png-overlay", observations
    )
    svg_root, ids = svg_by_id(paths["output"] / "figure.svg")
    del svg_root
    images = [element for element in ids["source-bitmap"][0].iter() if local_name(element.tag) == "image"]
    require(len(images) == 1, "E original PNG image is missing")
    for key, value in images[0].attrib.items():
        if local_name(key) == "href":
            require(value.startswith("data:image/png;base64,"), "E original PNG is not a base64 data URI")
            require(base64.b64decode(value.split(",", 1)[1]) == payload, "E embedded original bytes differ")
    require("roi-overlay" in ids and "layer-editable-overlays" in ids, "E editable overlay layer missing")
    capabilities = result.get("capabilities", {})
    require(capabilities.get("fully_vector") is False, "E raster edit falsely claims fully_vector")
    require(capabilities.get("raster_base_editable") is False, "E raster base falsely editable")
    require(capabilities.get("overlay_elements_editable") is True, "E overlay editability not declared")
    limitations = "\n".join(result.get("limitations", []))
    require("只有新增叠加层可编辑" in limitations and "未矢量化" in limitations, "E only-overlay-editable limitation missing")
    editable = result.get("result", {}).get("editable_source", {})
    require("only overlays are editable" in editable.get("structure", ""), "E editable_source structure overclaims raster editability")
    preservation = read_json(paths["figure"] / "layout.json")["preservation"]
    require(preservation.get("original_bytes_embedded_base64") is True and preservation.get("original_pixels_editable") is False, "E raster preservation record mismatch")
    # Enforce export success after checking everything that remains inspectable
    # in a backend-blocked environment.  Raster SVG geometry follows the actual
    # 32x24 source PNG, not the declared abstract-mode canvas dimensions.
    require(code == 0 and result.get("status") == "success", "E expected successful real export; code={} status={}: {}".format(code, result.get("status"), error_excerpt(result)))
    report = result.get("export_report", {})
    require(report.get("success") is True, "E exporter did not report success")
    png_path = paths["output"] / "figure.png"
    require(png_dimensions(png_path) == (100, 75), "E 32x24 source at 300 dpi should produce 100x75 pixels")
    assert_png_nonblank(png_path, report)
    return "original PNG bytes exact; fully_vector=false; overlays only editable"


def test_f(root: Path, observations: List[str]) -> str:
    del observations  # Pure deterministic SVG check; exporters are exercised in A/B/E.
    case_root = root / "F-two-workdirs"
    spec = abstract_spec(case_root / "input")
    first = render_module.build_figure(spec, str(case_root / "input"), str(case_root / "work-A"))
    second = render_module.build_figure(spec, str(case_root / "input"), str(case_root / "work-B"))
    first_bytes = Path(first["svg"]).read_bytes()
    second_bytes = Path(second["svg"]).read_bytes()
    require(first_bytes == second_bytes, "F independent work directories produced different SVG bytes")
    require(sha256_file(Path(first["svg"])) == sha256_file(Path(second["svg"])), "F SVG SHA256 mismatch")
    return "independent work directories produced {} identical SVG bytes".format(len(first_bytes))


def test_g(root: Path, observations: List[str]) -> str:
    case_root = root / "G-no-backend"
    case_root.mkdir(parents=True, exist_ok=True)
    svg_path = case_root / "tiny.svg"
    svg_path.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="20" height="10" viewBox="0 0 20 10"><rect width="20" height="10" fill="#0072B2"/></svg>\n',
        encoding="utf-8",
        newline="\n",
    )
    hidden_program_root = case_root / "no-installed-programs"
    empty_path = case_root / "empty-path"
    hidden_program_root.mkdir()
    empty_path.mkdir()
    names = ("PATH", "PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")
    old_environment = {name: os.environ.get(name) for name in names}
    sentinel = object()
    blocked_modules = ("cairosvg", "fitz", "pymupdf")
    old_modules = {name: sys.modules.get(name, sentinel) for name in blocked_modules}
    try:
        os.environ["PATH"] = str(empty_path)
        for name in names[1:]:
            os.environ[name] = str(hidden_program_root)
        # find_spec treats a None module entry as blocked; export_svg handles that
        # as unavailable.  This simulation is confined to check G only.
        for name in blocked_modules:
            sys.modules[name] = None
        report = export_module.export_figure(
            svg_path, case_root / "output", dpi=96, formats=("png",), timeout=15
        )
    finally:
        for name, value in old_environment.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        for name, old_module in old_modules.items():
            if old_module is sentinel:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old_module
    observations.append("G-no-backend: deliberately hidden PATH/browser roots and blocked cairosvg/PyMuPDF")
    require(report.get("success") is False, "G hidden-backend export falsely reported success")
    png_report = report.get("formats", {}).get("png", {})
    require(png_report.get("success") is False and png_report.get("backend") is None, "G PNG backend/success was fabricated")
    require(not (case_root / "output" / "tiny.png").exists(), "G hidden-backend run left a purported PNG")
    attempts = png_report.get("attempts", [])
    require(attempts and all(item.get("success") is False for item in attempts), "G an attempt falsely reports success")
    return "all simulated-missing backends failed honestly; success=false and no PNG"


def test_h(root: Path, observations: List[str]) -> str:
    """Full Matplotlib-style SVG edit, including real PNG and PDF exports."""
    case_root = root / "H-matplotlib-svg-edit"
    input_dir = case_root / "input"
    input_dir.mkdir(parents=True, exist_ok=True)
    source = """<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink"
     width="260.178524pt" height="192.651489pt" viewBox="0 0 260.178524 192.651489">
  <defs>
    <style id="matplotlib-style" type="text/css">*{stroke-linejoin:round;stroke-linecap:butt;}</style>
  </defs>
  <g id="figure_1">
    <g id="axes_1">
      <path id="untouched-grid" d="M 20 160 L 240 160" style="fill:none;stroke:#cccccc;stroke-width:0.8" />
      <g id="text_10"><text x="12" y="95" transform="rotate(-90 12 95)">旧Y轴</text></g>
      <g id="p0-s1-b2"><path id="series-path" d="M 55 125 L 100 70 L 145 105 L 195 45 L 195 125 Z" style="fill:#0072B2;stroke:#333333;stroke-width:0.8" /></g>
      <g id="image-group"><image id="linked-image" x="205" y="20" width="32" height="24" href="pixel.png" /></g>
    </g>
  </g>
</svg>
"""
    (input_dir / "figure03.svg").write_text(source, encoding="utf-8", newline="\n")
    pixel_payload = make_png()
    (input_dir / "pixel.png").write_bytes(pixel_payload)
    # The replacement text and exact color are independent verbatim work-order
    # paragraphs, rather than values invented only inside spec.json.
    paragraphs = [
        "Synthetic Matplotlib work order: preserve every unrelated SVG element and inline linked image resources.",
        "Corrected Y",
        "#D55E00",
    ]
    (input_dir / "task.md").write_text(
        "\n\n".join(paragraphs) + "\n", encoding="utf-8", newline="\n"
    )
    evidence = {
        "E_Y_LABEL": {"source_file": "task.md", "locator": "paragraph 2", "quote": "Corrected Y"},
        "E_SERIES_COLOR": {"source_file": "task.md", "locator": "paragraph 3", "quote": "#D55E00"},
    }
    case_id = "synthetic-H-matplotlib-edit"
    canvas = default_canvas()
    canvas["dpi"] = 96
    spec = {
        "schema_version": "source-bound-ga/3.0",
        "case_id": case_id,
        "mode": "edit",
        "canvas": canvas,
        "edit": {
            "source_file": "figure03.svg",
            "operations": [
                {
                    "type": "set_text", "target": "text_10", "text": "Corrected Y",
                    "eid": "E_Y_LABEL", "reason": "Apply the verbatim Y-label work order.",
                },
                {
                    "type": "set_fill", "target": "p0-s1-b2", "value": "#D55E00",
                    "eid": "E_SERIES_COLOR", "reason": "Apply the exact series color work order.",
                },
            ],
            "overlays": [],
        },
        "evidence": evidence,
        "contract_values": {},
        "uncertainties": [],
        "human_confirm": [],
    }
    case = {
        "case_id": case_id,
        "output_contract": {
            "edited_svg": {"required": True},
            "edit_report": {"required": True},
        },
    }
    code, result, paths = prepare_and_run(
        case_root, input_dir, spec, case, "H-matplotlib-svg-edit", observations
    )
    require(code == 0 and result.get("status") == "success", "H full prepare/run must succeed; code={} status={}: {}".format(code, result.get("status"), error_excerpt(result)))
    require(result.get("exceptions") == [], "H successful edit retained exceptions")

    svg_path = paths["output"] / "figure.svg"
    svg_root, ids = svg_by_id(svg_path)
    require(
        (svg_root.get("width"), svg_root.get("height"), svg_root.get("viewBox"))
        == ("260.178524pt", "192.651489pt", "0 0 260.178524 192.651489"),
        "H source pt dimensions/viewBox were not preserved",
    )
    require(len(ids.get("text_10", [])) == 1, "H group text_10 is missing/not unique")
    require("".join(ids["text_10"][0].itertext()) == "Corrected Y", "H group set_text did not change visible text")
    require("旧Y轴" not in "".join(svg_root.itertext()), "H old Y-axis text remains visible")
    require(len(ids.get("p0-s1-b2", [])) == 1 and len(ids.get("series-path", [])) == 1, "H target path IDs are missing/not unique")
    path = ids["series-path"][0]
    require(path.get("fill") == "#D55E00", "H group set_fill path attribute did not take effect")
    require("fill:#D55E00" in path.get("style", "") and "fill:#0072B2" not in path.get("style", ""), "H group set_fill did not replace the old inline style color")

    require(len(ids.get("linked-image", [])) == 1, "H linked image lost its id")
    image_uris = [value for key, value in ids["linked-image"][0].attrib.items() if local_name(key) == "href"]
    require(image_uris and all(value.startswith("data:image/png;base64,") for value in image_uris), "H linked image was not inlined as PNG base64")
    for value in image_uris:
        require(base64.b64decode(value.split(",", 1)[1]) == pixel_payload, "H inlined pixel bytes differ from pixel.png")
    preservation = read_json(paths["figure"] / "layout.json")["preservation"]
    require(preservation.get("violation_count") == 0, "H image inlining/edit caused preservation violations")
    preserved_ids = {item.get("id"): item for item in preservation.get("elements", []) if isinstance(item, Mapping)}
    for identifier in ("linked-image", "image-group"):
        entry = preserved_ids.get(identifier, {})
        require(str(entry.get("status", "")).startswith("authorized_"), "H {} lacks authorized inlining lineage status: {!r}".format(identifier, entry))
    require(preserved_ids.get("untouched-grid", {}).get("status") == "unchanged", "H untouched Matplotlib grid was not preserved")

    operation_records = [item for item in result.get("change_records", []) if "operation_index" in item]
    require(len(operation_records) == 2, "H did not retain both distinct operation records")
    for record, eid, quote in zip(operation_records, ("E_Y_LABEL", "E_SERIES_COLOR"), ("Corrected Y", "#D55E00")):
        require(record.get("eid") == eid, "H operation is not bound to its task.md evidence eid")
        operation_source = record.get("source", {})
        require(operation_source.get("source_file") == "task.md" and operation_source.get("quote") == quote, "H operation provenance does not quote the work order")
        require(record.get("before_xml_sha256") != record.get("after_xml_sha256"), "H operation record has no actual target change")

    mapped = result.get("result", {})
    require(set(mapped) == {"edited_svg", "edit_report"}, "H output_contract alias keys were not preserved exactly")
    for field, artifact_name in (("edited_svg", "figure.svg"), ("edit_report", "change_records.json")):
        value = mapped.get(field)
        require(isinstance(value, Mapping) and value.get("path") == artifact_name, "H required {} is empty/not mapped".format(field))
        require(value.get("bytes", 0) > 0 and value.get("sha256"), "H required {} descriptor lacks bytes/hash".format(field))
        require(sha256_file(paths["output"] / artifact_name) == value.get("sha256"), "H {} descriptor hash is not live".format(field))
        require(result.get(field) == value, "H top-level {} alias differs from mapped value".format(field))

    report = result.get("export_report", {})
    require(report.get("success") is True, "H real PNG/PDF exporter report is not successful")
    target = report.get("target_pixels", {})
    require(target.get("source_width") == "260.178524pt" and target.get("source_height") == "192.651489pt", "H exporter ignored CSS pt source units")
    require((target.get("width"), target.get("height")) == (347, 257), "H CSS pt geometry did not produce the expected 347x257 pixel target")
    for fmt in ("png", "pdf"):
        item = report.get("formats", {}).get(fmt, {})
        require(item.get("success") is True and item.get("backend"), "H {} did not really succeed on a named backend".format(fmt))
    png_path = paths["output"] / "figure.png"
    require(png_dimensions(png_path) == (347, 257), "H actual PNG dimensions differ from CSS pt target")
    assert_png_nonblank(png_path, report)
    require(pdf_page_count(paths["output"] / "figure.pdf") == 1, "H real PDF is not one page")
    return "group edits effective; task.md evidence; inline lineage preserved; edited_svg/edit_report populated; real PNG/PDF"


def test_i1(root: Path, observations: List[str]) -> str:
    def mutate(spec: Dict[str, Any]) -> None:
        spec["canvas"].update({"dpi": 72, "exports": ["png"]})
        spec["human_confirm"] = ["Synthetic reviewer must confirm the final abstract interpretation."]

    code, result, paths, _ = run_abstract_variant(root, "I1-human-confirm", observations, mutate=mutate)
    require(code == 2 and result.get("status") == "partial", "I1 non-empty human_confirm must force partial; got code={} status={}".format(code, result.get("status")))
    require("human_confirmation_pending" in checks_by_code(result), "I1 human_confirmation_pending warning is missing")
    require(result.get("human_confirm"), "I1 unresolved confirmation items were dropped")
    require((paths["output"] / "figure.svg").is_file(), "I1 complete abstract did not retain its SVG")
    require(result.get("export_report", {}).get("success") is True, "I1 export failed, so the test did not isolate human_confirm behavior")
    return "complete exported abstract stayed partial with human_confirmation_pending"


def test_i2(root: Path, observations: List[str]) -> str:
    def fast(spec: Dict[str, Any]) -> None:
        spec["canvas"].update({"dpi": 72, "exports": ["png"]})

    def mismatch(spec: Dict[str, Any]) -> None:
        spec["case_id"] = "deliberately-mismatched-synthetic-case-id"

    code, result, _, returned_spec = run_abstract_variant(
        root, "I2-case-id-mismatch", observations, mutate=fast, spec_override=mismatch
    )
    require(returned_spec.get("case_id") == "deliberately-mismatched-synthetic-case-id", "I2 override was undone by automatic case-id synchronization")
    require(code in (1, 2) and result.get("status") in ("partial", "failed"), "I2 mismatched spec.case_id must be partial/failed; got code={} status={}".format(code, result.get("status")))
    require("case_id_mismatch" in checks_by_code(result), "I2 case_id_mismatch audit is missing")
    return "deliberate spec/case identity mismatch rejected as {}".format(result.get("status"))


def test_j(root: Path, observations: List[str]) -> str:
    """A marker-bearing SVG must not be silently degraded by PyMuPDF."""
    case_root = root / "J-marker-pymupdf-skip"
    case_root.mkdir(parents=True, exist_ok=True)
    svg_path = case_root / "tiny.svg"
    svg_path.write_text(
        """<svg xmlns="http://www.w3.org/2000/svg" width="32" height="20" viewBox="0 0 32 20">
  <defs><marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="4" markerHeight="4" orient="auto"><path d="M 0 0 L 10 5 L 0 10 z" fill="#0072B2" /></marker></defs>
  <line id="marked-line" x1="3" y1="10" x2="27" y2="10" stroke="#0072B2" stroke-width="2" marker-end="url(#arrow)" />
</svg>
""",
        encoding="utf-8",
        newline="\n",
    )
    hidden_program_root = case_root / "no-installed-programs"
    empty_path = case_root / "empty-path"
    hidden_program_root.mkdir()
    empty_path.mkdir()
    names = ("PATH", "PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")
    old_environment = {name: os.environ.get(name) for name in names}
    sentinel = object()
    old_cairosvg = sys.modules.get("cairosvg", sentinel)
    try:
        os.environ["PATH"] = str(empty_path)
        for name in names[1:]:
            os.environ[name] = str(hidden_program_root)
        # Block only CairoSVG at module discovery.  Empty PATH/program roots hide
        # rsvg-convert, Inkscape, and every browser; fitz/pymupdf remain available.
        sys.modules["cairosvg"] = None
        report = export_module.export_figure(
            svg_path, case_root / "output", dpi=96, formats=("png",), timeout=15
        )
    finally:
        for name, value in old_environment.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        if old_cairosvg is sentinel:
            sys.modules.pop("cairosvg", None)
        else:
            sys.modules["cairosvg"] = old_cairosvg
    observations.append("J-marker-pymupdf-skip: browser/rsvg/Inkscape/CairoSVG hidden; real fitz module left untouched")
    require(report.get("success") is False, "J marker export must fail rather than claim success")
    png_report = report.get("formats", {}).get("png", {})
    require(png_report.get("success") is False and png_report.get("backend") is None, "J fabricated a successful PNG backend")
    attempts = png_report.get("attempts", [])
    pymupdf_attempts = [item for item in attempts if item.get("backend") == "pymupdf"]
    require(len(pymupdf_attempts) == 1, "J expected exactly one audited PyMuPDF attempt")
    attempt = pymupdf_attempts[0]
    require(attempt.get("compatibility_skip") is True and attempt.get("success") is False, "J PyMuPDF did not record compatibility_skip=true")
    require("marker" in str(attempt.get("error", "")), "J PyMuPDF skip does not identify the original marker")
    require(not (case_root / "output" / "tiny.png").exists(), "J marker fidelity failure left a purported PNG")
    return "marker-end forced honest failure; PyMuPDF compatibility_skip=true; no PNG"


def test_k(root: Path, observations: List[str]) -> str:
    """Repeated runs must not embed an old or current result.md self-hash."""
    case_root = root / "K-repeat-result-self-hash"
    input_dir = case_root / "input"
    input_dir.mkdir(parents=True, exist_ok=True)
    (input_dir / "tiny.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="32" height="24" viewBox="0 0 32 24"><rect width="32" height="24" fill="#0072B2"/><text x="4" y="16" fill="#ffffff">K</text></svg>\n',
        encoding="utf-8",
        newline="\n",
    )
    (input_dir / "task.md").write_text(
        "Synthetic consecutive-run regression: preserve the source SVG and avoid embedding result.md's own SHA256.\n",
        encoding="utf-8",
        newline="\n",
    )
    case_id = "synthetic-K-repeat-result"
    spec = {
        "schema_version": "source-bound-ga/3.0",
        "case_id": case_id,
        "mode": "edit",
        "canvas": {"width": 640, "height": 480, "dpi": 72, "font_family": "Arial", "exports": ["png"]},
        "edit": {"source_file": "tiny.svg", "operations": [], "overlays": []},
        "evidence": {},
        "contract_values": {},
        "uncertainties": [],
        "human_confirm": [],
    }
    case = {"case_id": case_id, "output_contract": {"edited_svg": {"required": True}}}
    first_code, first_result, paths = prepare_and_run(
        case_root, input_dir, spec, case, "K-repeat-result-first", observations, timeout_seconds=120.0
    )
    require(first_code == 0 and first_result.get("status") == "success", "K first run was not successful: " + error_excerpt(first_result))
    result_md = paths["output"] / "result.md"
    require(result_md.is_file(), "K first result.md is missing")
    old_hash = sha256_file(result_md)
    args = argparse.Namespace(
        case=str(paths["case"]), input=str(input_dir), work=str(paths["work"]),
        output=str(paths["output"]), spec=str(paths["spec"]), timeout_seconds=120.0,
    )
    second_code = run_case_module.run_case(args)
    second = read_json(paths["output"] / "result.json")
    record_backends("K-repeat-result-second", second, observations)
    require(second_code == 0 and second.get("status") == "success", "K second run was not successful: " + error_excerpt(second))
    markdown = result_md.read_text(encoding="utf-8")
    live_hash = sha256_file(result_md)
    require("`{}`".format(old_hash) not in markdown, "K second result.md embeds the preceding run's result.md SHA256")
    require("`{}`".format(live_hash) not in markdown, "K result.md embeds its own current SHA256")
    require("its live SHA256 is recorded in `result.json`; no self-referential hash is embedded here." in markdown, "K result.md lacks the explicit live-SHA statement")
    artifacts = {item.get("path"): item for item in second.get("artifacts", [])}
    require(artifacts.get("result.md", {}).get("sha256") == live_hash, "K result.json does not carry the live result.md SHA256")
    return "second same-directory run omitted old/current self-hash and recorded the live SHA256"


def main(argv: Optional[Sequence[str]] = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--keep", help="optional new directory in which to retain synthetic test artifacts outside the Skill")
    args = parser.parse_args(list(argv))
    if args.keep and Path(args.keep).exists():
        raise SystemExit("--keep directory must not already exist; no existing artifacts are overwritten")
    print("Graphical-abstract synthetic regression selfcheck (no benchmark, no score).", flush=True)
    print("Only G/J simulate missing or incompatible exporters; positive exports are real and unmocked.", flush=True)
    observations: List[str] = []
    # This host has Chrome at the user-declared absolute path, but some process
    # environments omit PROGRAMFILES(X86), which export_svg uses for discovery.
    # Supply the real installation root only for this process; never replace or
    # mock the exporter/browser.  G still overrides all discovery roots itself.
    chrome_env_name = "PROGRAMFILES(X86)"
    old_chrome_root = os.environ.get(chrome_env_name)
    if os.name == "nt" and CHROME_PATH.is_file() and not old_chrome_root:
        os.environ[chrome_env_name] = str(CHROME_PATH.parents[3])
        observations.append("Environment: discovered real Chrome via PROGRAMFILES(X86)={}".format(os.environ[chrome_env_name]))
    tests: List[Tuple[str, Callable[[Path, List[str]], str]]] = [
        ("A positive four-role abstract + real exports", test_a),
        ("B non-default 1200x760 canvas at 300 dpi", test_b),
        ("C1 missing unit must be partial", test_c_missing_unit),
        ("C2 duplicate cells with aggregation=none", test_c_duplicate_none),
        ("C3 unknown evidence eid", test_c_bad_eid),
        ("C4 mismatched source quote", test_c_bad_quote),
        ("C5 unknown output_contract field", test_c_unknown_contract),
        ("C6 truncation retains data-full-text", test_c_truncation),
        ("D SVG source-preserving edits", test_d),
        ("E PNG overlay preservation/capabilities", test_e),
        ("F deterministic SVG across independent work dirs", test_f),
        ("G exporter reports unavailable backends honestly", test_g),
        ("H Matplotlib SVG group edits + aliases + real exports", test_h),
        ("I1 non-empty human_confirm forces partial", test_i1),
        ("I2 deliberate spec.case_id mismatch is rejected", test_i2),
        ("J marker fidelity skips incompatible PyMuPDF", test_j),
        ("K consecutive runs avoid result.md self-hash", test_k),
    ]
    passed = 0
    failed = 0
    failures: List[str] = []
    try:
        with contextlib.ExitStack() as stack:
            if args.keep:
                root = Path(args.keep).resolve()
                root.mkdir(parents=True, exist_ok=False)
                print("Retaining synthetic artifacts under {}.".format(root), flush=True)
            else:
                root = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="graphical-abstract-selfcheck-")))
            for name, test in tests:
                try:
                    detail = test(root, observations)
                except Exception as exc:
                    failed += 1
                    message = "{}: {}".format(type(exc).__name__, exc)
                    failures.append(name + ": " + message)
                    print("FAIL {} -- {}".format(name, message), flush=True)
                    if not isinstance(exc, CheckFailed):
                        traceback.print_exc(limit=4)
                else:
                    passed += 1
                    print("PASS {} -- {}".format(name, detail), flush=True)
    finally:
        if old_chrome_root is None:
            os.environ.pop(chrome_env_name, None)
        else:
            os.environ[chrome_env_name] = old_chrome_root
    print("Actual/simulated export observations:", flush=True)
    if observations:
        for item in observations:
            print("  " + item, flush=True)
    else:
        print("  No export reports were produced.", flush=True)
    print("SUMMARY total={} PASS={} FAIL={} SKIP=0".format(len(tests), passed, failed), flush=True)
    if failures:
        print("Failures:", flush=True)
        for item in failures:
            print("  " + item, flush=True)
    print("Synthetic regression only; no benchmark was run and no benchmark score is claimed.", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
