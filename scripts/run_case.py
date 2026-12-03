#!/usr/bin/env python3
"""Orchestrate, independently audit, and deliver one graphical-abstract case.

The renderer remains responsible only for deterministic construction.  This
entry point re-reads persisted artifacts, re-resolves chart data, checks source
quotes, verifies exports, repeats SVG rendering, and assembles an honest result.
It never installs dependencies and never fabricates benchmark measurements.
"""
from __future__ import annotations

import argparse
import base64
import copy
import datetime as _datetime
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import struct
import sys
import time
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
import xml.etree.ElementTree as ET

from common import (
    artifact_record,
    base_result,
    canonical_json,
    case_identifier,
    normalise_evidence,
    read_json,
    relative_input_path,
    safe_id,
    sha256_file,
    write_json,
    write_text,
)
from data import resolution_digest, resolve_chart
from export_svg import export_figure
from render import build_figure

ROLES = ("problem", "method", "result", "conclusion")
RELATIONS = {"activates", "inhibits", "binds", "transport", "undirected"}
DELIVERY_FILES = (
    "content_map.json",
    "checks.json",
    "export_report.json",
    "spec.json",
    "change_records.json",
    "figure.svg",
    "figure.png",
    "figure.pdf",
    "figure_gray.png",
    "preview_pdf.png",
)
FIXED_RESULT_FIELDS = {
    "schema_version", "case_id", "status", "status_reason", "sources", "evidence",
    "uncertainties", "human_confirm", "change_records", "artifacts", "checks",
    "export_report", "capabilities", "limitations", "reproducibility",
    "output_contract", "result", "exceptions",
}


def _utc_now() -> str:
    return _datetime.datetime.now(_datetime.timezone.utc).isoformat()


def _error_text(exc: BaseException, limit: int = 1800) -> str:
    text = "{}: {}".format(type(exc).__name__, exc)
    return text if len(text) <= limit else text[:limit] + "...[truncated]"


def _finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _nonempty(value: Any) -> bool:
    return value is not None and value != "" and value != [] and value != {}


def _dedupe(values: Iterable[Any]) -> List[Any]:
    output: List[Any] = []
    seen = set()
    for value in values:
        try:
            key = canonical_json(value)
        except Exception:
            key = str(value)
        if key not in seen:
            seen.add(key)
            output.append(value)
    return output


def _reject_constant(token: str) -> None:
    raise ValueError("Non-finite JSON number is forbidden: {}".format(token))


def _unique_object(pairs: Sequence[Tuple[str, Any]]) -> Dict[str, Any]:
    output: Dict[str, Any] = {}
    for key, value in pairs:
        if key in output:
            raise ValueError("Duplicate JSON object key: {!r}".format(key))
        output[key] = value
    return output


def _read_unique_json_object(path: Path, label: str) -> Dict[str, Any]:
    with path.open("r", encoding="utf-8-sig") as handle:
        value = json.load(
            handle,
            parse_constant=_reject_constant,
            object_pairs_hook=_unique_object,
        )
    if not isinstance(value, dict):
        raise ValueError("{} root must be an object".format(label))
    # This also rejects non-serializable/non-finite values before any later I/O.
    canonical_json(value)
    return value


def _read_spec(path: Path) -> Dict[str, Any]:
    return _read_unique_json_object(path, "spec.json")


def _read_case(path: Path) -> Dict[str, Any]:
    return _read_unique_json_object(path, "case.json")


class Audit:
    """Ordered, JSON-safe findings and measured stage records."""

    def __init__(self) -> None:
        self.errors: List[Dict[str, Any]] = []
        self.warnings: List[Dict[str, Any]] = []
        self.details: Dict[str, Any] = {}
        self.force_partial = False
        self._error_keys = set()
        self._warning_keys = set()

    def error(self, code: str, message: str, stage: str = "validation", **details: Any) -> None:
        item = {"code": code, "message": str(message), "stage": stage}
        if details:
            item["details"] = details
        key = canonical_json(item)
        if key not in self._error_keys:
            self._error_keys.add(key)
            self.errors.append(item)

    def warning(
        self,
        code: str,
        message: str,
        stage: str = "validation",
        *,
        scientific: bool = False,
        unit: bool = False,
        **details: Any,
    ) -> None:
        item = {
            "code": code,
            "message": str(message),
            "stage": stage,
            "scientific_or_unit": bool(scientific or unit),
        }
        if details:
            item["details"] = details
        key = canonical_json(item)
        if key not in self._warning_keys:
            self._warning_keys.add(key)
            self.warnings.append(item)
        if scientific or unit:
            self.force_partial = True

    def exception_strings(self) -> List[str]:
        return ["{}: {}".format(item["code"], item["message"]) for item in self.errors]

    def as_dict(self, status: Optional[str] = None) -> Dict[str, Any]:
        output: Dict[str, Any] = {
            "errors": self.errors,
            "warnings": self.warnings,
            "error_count": len(self.errors),
            "warning_count": len(self.warnings),
            "scientific_or_unit_warning": self.force_partial,
            "details": self.details,
        }
        if status is not None:
            output["final_status"] = status
        return output


class Deadline:
    def __init__(self, seconds: float) -> None:
        if not _finite_number(seconds) or float(seconds) <= 0:
            raise ValueError("--timeout-seconds must be finite and positive")
        self.seconds = float(seconds)
        self.started = time.monotonic()
        # Keep a material share for exporters, whose own timeout is shared by all
        # formats.  Small test budgets use a proportional reserve instead.
        self.export_reserve = (
            max(0.5, self.seconds * 0.40)
            if self.seconds <= 10
            else min(180.0, max(20.0, self.seconds * 0.25))
        )
        self.final_reserve = min(30.0, max(0.25, self.seconds * 0.04))

    def remaining(self) -> float:
        return max(0.0, self.seconds - (time.monotonic() - self.started))

    def before_export(self) -> float:
        return max(0.0, self.remaining() - self.export_reserve)


class Recorder:
    def __init__(self, audit: Audit) -> None:
        self.audit = audit
        self.stages: List[Dict[str, Any]] = []

    def run(
        self,
        name: str,
        function: Callable[[], Any],
        *,
        reserve_for_export: bool = False,
        deadline: Optional[Deadline] = None,
    ) -> Any:
        started_at = _utc_now()
        started = time.monotonic()
        record: Dict[str, Any] = {"stage": name, "started_at": started_at}
        no_reserved_time = reserve_for_export and deadline is not None and deadline.before_export() <= 0
        no_time_at_all = not reserve_for_export and deadline is not None and deadline.remaining() <= 0
        if no_reserved_time or no_time_at_all:
            message = (
                "Deadline reserve exhausted before stage {}; export time was protected.".format(name)
                if no_reserved_time else "Total deadline exhausted before stage {}.".format(name)
            )
            record.update({
                "status": "skipped_deadline",
                "finished_at": _utc_now(),
                "duration_seconds": round(time.monotonic() - started, 6),
                "error": message,
            })
            self.stages.append(record)
            self.audit.error("deadline_stage_skipped", message, stage=name)
            return None
        try:
            value = function()
        except Exception as exc:
            message = _error_text(exc)
            record.update({"status": "error", "error": message})
            self.audit.error("stage_exception", message, stage=name)
            return None
        else:
            record["status"] = "completed"
            return value
        finally:
            record["finished_at"] = _utc_now()
            record["duration_seconds"] = round(time.monotonic() - started, 6)
            self.stages.append(record)


# ---------------------------------------------------------------------------
# Source/specification validation (independent of render.py's own validation).


def _is_inferred(value: Any) -> bool:
    if isinstance(value, Mapping):
        if value.get("inferred") is True or str(value.get("status", "")).casefold() == "inferred":
            return True
        return any(_is_inferred(item) for item in value.values())
    if isinstance(value, list):
        return any(_is_inferred(item) for item in value)
    return False


def _inventory_files(inventory: Any) -> Dict[str, Dict[str, Any]]:
    output = {}
    if isinstance(inventory, Mapping) and isinstance(inventory.get("files"), list):
        for item in inventory["files"]:
            if isinstance(item, Mapping) and isinstance(item.get("file"), str):
                output[item["file"]] = dict(item)
    return output


def _validate_evidence(
    spec: Mapping[str, Any],
    input_dir: Path,
    text_sources: Any,
    inventory: Any,
    audit: Audit,
) -> Dict[str, Any]:
    evidence = spec.get("evidence")
    if not isinstance(evidence, Mapping):
        audit.error("spec_evidence_schema", "evidence must be an object keyed by unique eid.", stage="spec_validation")
        return {}
    saved = {}
    if isinstance(text_sources, list):
        for item in text_sources:
            if isinstance(item, Mapping) and isinstance(item.get("file"), str):
                saved[item["file"]] = item
    else:
        audit.error("text_sources_missing", "work/text_sources.json is missing or is not an array.", stage="evidence_validation")
    declared_files = _inventory_files(inventory)
    checked = {}
    for eid, item in evidence.items():
        where = "evidence.{}".format(eid)
        if not isinstance(eid, str) or not eid.strip() or not isinstance(item, Mapping):
            audit.error("evidence_schema", "{} must have a non-empty string eid and object value.".format(where), stage="evidence_validation")
            continue
        if _is_inferred(item):
            audit.error("evidence_inferred_forbidden", "{} uses inferred status/metadata; inference cannot bypass evidence checks.".format(where), stage="evidence_validation")
        source_file = item.get("source_file")
        locator = item.get("locator")
        quote = item.get("quote")
        if not all(isinstance(value, str) and value.strip() for value in (source_file, locator, quote)):
            audit.error("evidence_fields", "{} requires non-empty source_file, locator, and quote strings.".format(where), stage="evidence_validation")
            continue
        if source_file.strip().casefold() == "inferred" or Path(source_file).is_absolute():
            audit.error("evidence_source_invalid", "{} has an inferred or absolute source_file.".format(where), stage="evidence_validation")
            continue
        source = saved.get(source_file)
        if source is None:
            audit.error("evidence_text_source_missing", "{}: {} has no corresponding saved full text in work/text_sources.json.".format(where, source_file), stage="evidence_validation")
            continue
        try:
            real_source = relative_input_path(input_dir, source_file)
        except Exception as exc:
            audit.error("evidence_source_missing", "{} source_file is not a real input: {}".format(where, _error_text(exc)), stage="evidence_validation")
            continue
        if declared_files and source_file not in declared_files:
            audit.error("evidence_not_inventoried", "{} source_file {} is absent from input_inventory.json.".format(where, source_file), stage="evidence_validation")
        elif declared_files:
            recorded_hash = declared_files[source_file].get("sha256")
            if recorded_hash and recorded_hash != sha256_file(real_source):
                audit.error("evidence_source_changed", "{} source_file hash differs from inventory.".format(where), stage="evidence_validation")
        saved_hash = source.get("sha256")
        if saved_hash and saved_hash != sha256_file(real_source):
            audit.error("text_source_stale", "{} saved text hash differs from the real input.".format(where), stage="evidence_validation")
        full_text = source.get("text")
        if not isinstance(full_text, str):
            audit.error("text_source_full_text_missing", "{} corresponding text source has no saved text string.".format(where), stage="evidence_validation")
            continue
        normalised_quote = normalise_evidence(quote)
        if not normalised_quote or normalised_quote not in normalise_evidence(full_text):
            audit.error("evidence_quote_mismatch", "{} quote does not normalise-match the saved full text.".format(where), stage="evidence_validation")
        match = re.fullmatch(r"\s*(page|paragraph)\s+(\d+)\s*", locator, flags=re.IGNORECASE)
        if not match:
            audit.error("evidence_locator_invalid", "{} locator {!r} must be 'page N' or 'paragraph N'.".format(where, locator), stage="evidence_validation")
        else:
            kind, number_text = match.group(1).casefold(), match.group(2)
            number = int(number_text)
            units = source.get("pages" if kind == "page" else "paragraphs")
            key = "page" if kind == "page" else "paragraph"
            unit = None
            if isinstance(units, list):
                unit = next((candidate for candidate in units if isinstance(candidate, Mapping) and candidate.get(key) == number), None)
            if number < 1 or unit is None:
                audit.error("evidence_locator_out_of_range", "{} locator {} does not identify a saved {}.".format(where, locator, kind), stage="evidence_validation")
            elif normalised_quote not in normalise_evidence(str(unit.get("text", ""))):
                audit.error("evidence_locator_quote_mismatch", "{} quote is in saved full text but not in its declared {}.".format(where, locator), stage="evidence_validation")
        checked[eid] = dict(item)
    audit.details["evidence"] = {"declared": len(evidence), "checked_records": len(checked), "saved_text_sources": len(saved)}
    return checked


def _require_eid(value: Any, eids: Mapping[str, Any], where: str, audit: Audit) -> None:
    if not isinstance(value, str) or not value.strip():
        audit.error("scientific_eid_required", "{} requires an evidence eid.".format(where), stage="spec_validation")
    elif value not in eids:
        audit.error("scientific_eid_unknown", "{} references unknown eid {!r}.".format(where, value), stage="spec_validation")


def _validate_chart_spec(panel: Mapping[str, Any], index: int, audit: Audit) -> None:
    chart = panel.get("chart")
    where = "panels[{}].chart".format(index)
    if not isinstance(chart, Mapping) or chart.get("type") not in ("bar", "line"):
        audit.error("chart_schema", "{} must be an object with type bar/line.".format(where), stage="spec_validation")
        return
    data = chart.get("data")
    if not isinstance(data, Mapping):
        audit.error("chart_data_schema", "{}.data must be an object.".format(where), stage="spec_validation")
        return
    for key in ("file", "x_column", "y_column"):
        if not isinstance(data.get(key), str) or not data.get(key):
            audit.error("chart_explicit_binding", "{}.data.{} must be an explicit non-empty string.".format(where, key), stage="spec_validation")
    # Defaults are useful in the data API but are not allowed to hide scientific
    # decisions in the Agent-authored case specification.
    if "group_column" not in data:
        audit.error("chart_group_not_explicit", "{}.data.group_column must be explicit (use null for no grouping).".format(where), stage="spec_validation")
    if "filters" not in data:
        audit.error("chart_filters_not_explicit", "{}.data.filters must be explicit (use [] for no filters).".format(where), stage="spec_validation")
    if "aggregation" not in data:
        audit.error("chart_aggregation_not_explicit", "{}.data.aggregation must be explicit; 'none' rejects duplicate cells.".format(where), stage="spec_validation")


def _validate_abstract_spec(spec: Mapping[str, Any], eids: Mapping[str, Any], audit: Audit) -> None:
    narrative = spec.get("narrative")
    panels = spec.get("panels")
    if not isinstance(narrative, Mapping):
        audit.error("abstract_narrative_schema", "abstract mode requires a narrative object.", stage="spec_validation")
        narrative = {}
    if not isinstance(panels, list):
        audit.error("abstract_panels_schema", "abstract mode requires a panels array.", stage="spec_validation")
        panels = []
    panel_roles = {role: 0 for role in ROLES}
    seen_panels = set()
    for index, panel in enumerate(panels):
        where = "panels[{}]".format(index)
        if not isinstance(panel, Mapping):
            audit.error("panel_schema", "{} must be an object.".format(where), stage="spec_validation")
            continue
        pid, role, kind = panel.get("id"), panel.get("role"), panel.get("kind")
        if not isinstance(pid, str) or not pid.strip() or pid in seen_panels:
            audit.error("panel_id_invalid", "{}.id must be non-empty and unique.".format(where), stage="spec_validation")
        else:
            seen_panels.add(pid)
        if role not in ROLES:
            audit.error("panel_role_invalid", "{}.role must be one of {}.".format(where, list(ROLES)), stage="spec_validation")
        else:
            panel_roles[role] += 1
        if kind not in ("mechanism", "flow", "chart", "text"):
            audit.error("panel_kind_invalid", "{}.kind is unsupported.".format(where), stage="spec_validation")
            continue
        narrative_item = narrative.get(role, {}) if isinstance(role, str) else {}
        fallback_eid = narrative_item.get("eid") if isinstance(narrative_item, Mapping) else None
        if panel.get("title"):
            if "eid" in panel:
                _require_eid(panel.get("eid"), eids, where, audit)
            elif fallback_eid:
                _require_eid(fallback_eid, eids, where + ".title (role narrative fallback)", audit)
            else:
                audit.error("panel_title_eid_required", "{} has scientific title text but no panel/role evidence eid.".format(where), stage="spec_validation")
        if "eid" in panel and panel.get("eid") is not None:
            _require_eid(panel.get("eid"), eids, where, audit)
        if kind in ("mechanism", "flow"):
            nodes, edges = panel.get("nodes"), panel.get("edges", [])
            if not isinstance(nodes, list) or not nodes or not isinstance(edges, list):
                audit.error("mechanism_schema", "{} requires non-empty nodes and an edges array.".format(where), stage="spec_validation")
                continue
            node_ids = set()
            for node_index, node in enumerate(nodes):
                nw = "{}.nodes[{}]".format(where, node_index)
                if not isinstance(node, Mapping):
                    audit.error("node_schema", nw + " must be an object.", stage="spec_validation")
                    continue
                if not isinstance(node.get("id"), str) or node.get("id") in node_ids:
                    audit.error("node_id_invalid", nw + ".id must be unique and non-empty.", stage="spec_validation")
                node_ids.add(node.get("id"))
                _require_eid(node.get("eid"), eids, nw, audit)
            edge_ids = set()
            for edge_index, edge in enumerate(edges):
                ew = "{}.edges[{}]".format(where, edge_index)
                if not isinstance(edge, Mapping):
                    audit.error("edge_schema", ew + " must be an object.", stage="spec_validation")
                    continue
                edge_id = edge.get("id")
                if not isinstance(edge_id, str) or edge_id in edge_ids:
                    audit.error("edge_id_invalid", ew + ".id must be unique and non-empty.", stage="spec_validation")
                edge_ids.add(edge_id)
                _require_eid(edge.get("eid"), eids, ew, audit)
                if edge.get("source") not in node_ids or edge.get("target") not in node_ids:
                    audit.error("edge_node_reference", ew + " source/target must reference declared nodes.", stage="spec_validation")
                relation = edge.get("relation")
                if relation not in RELATIONS:
                    audit.error("edge_relation_forbidden", ew + ".relation must exactly equal one of {}; pattern/relation substitution is forbidden.".format(sorted(RELATIONS)), stage="spec_validation")
                if "putative" not in edge:
                    audit.error("edge_putative_required", ew + ".putative must be explicit so an omission cannot become established causality.", stage="spec_validation")
                elif not isinstance(edge.get("putative"), bool):
                    audit.error("edge_putative_schema", ew + ".putative must be boolean.", stage="spec_validation")
                # Undirected association and every putative claim must use the
                # renderer's actual dashed path, not merely a verbal qualifier.
                if (relation == "undirected" or edge.get("putative") is True) and edge.get("putative") is not True:
                    audit.error("related_edge_must_be_dashed", ew + " is associative/putative and must set putative=true so the SVG edge is dashed.", stage="spec_validation")
            scale = panel.get("scale_bar")
            if scale is not None:
                if not isinstance(scale, Mapping):
                    audit.error("scale_bar_schema", where + ".scale_bar must be an object.", stage="spec_validation")
                else:
                    _require_eid(scale.get("eid"), eids, where + ".scale_bar", audit)
        elif kind == "chart":
            _validate_chart_spec(panel, index, audit)
        else:
            items = panel.get("items")
            if not isinstance(items, list) or not items:
                audit.error("text_panel_schema", where + " requires a non-empty items array.", stage="spec_validation")
            else:
                for item_index, item in enumerate(items):
                    iw = "{}.items[{}]".format(where, item_index)
                    if not isinstance(item, Mapping) or not isinstance(item.get("text"), str) or not item.get("text").strip():
                        audit.error("text_item_schema", iw + " requires non-empty scientific text.", stage="spec_validation")
                    if isinstance(item, Mapping):
                        _require_eid(item.get("eid"), eids, iw, audit)
    for role in ROLES:
        item = narrative.get(role)
        if not isinstance(item, Mapping):
            audit.error("abstract_role_missing", "narrative.{} is required; use status=not_in_material with a reason only when supported by material review.".format(role), stage="spec_validation")
            continue
        if item.get("status") == "not_in_material":
            if not isinstance(item.get("reason"), str) or not item.get("reason").strip():
                audit.error("not_in_material_reason_required", "narrative.{} requires an explicit non-empty reason.".format(role), stage="spec_validation")
        else:
            if item.get("status") == "inferred" or item.get("inferred") is True:
                audit.error("narrative_inferred_forbidden", "narrative.{} cannot use inferred status.".format(role), stage="spec_validation")
            if not isinstance(item.get("text"), str) or not item.get("text").strip():
                audit.error("narrative_text_required", "narrative.{}.text is required.".format(role), stage="spec_validation")
            _require_eid(item.get("eid"), eids, "narrative." + role, audit)
        if panel_roles[role] == 0 and item.get("status") != "not_in_material":
            audit.error("abstract_role_panel_missing", "No panel carries role {}; declare a panel or explicit not_in_material+reason.".format(role), stage="spec_validation")
    title = spec.get("title")
    if title is not None:
        if not isinstance(title, Mapping) or not isinstance(title.get("text"), str) or not title.get("text").strip():
            audit.error("figure_title_schema", "title must contain non-empty text.", stage="spec_validation")
        if isinstance(title, Mapping):
            _require_eid(title.get("eid"), eids, "title", audit)
    if spec.get("layout", "hero") not in ("hero", "balanced", "data_focus"):
        audit.error("layout_invalid", "layout must be hero/balanced/data_focus.", stage="spec_validation")


def _validate_edit_spec(spec: Mapping[str, Any], input_dir: Path, eids: Mapping[str, Any], audit: Audit) -> None:
    edit = spec.get("edit")
    if not isinstance(edit, Mapping):
        audit.error("edit_schema", "edit mode requires an edit object.", stage="spec_validation")
        return
    source_file = edit.get("source_file")
    if not isinstance(source_file, str) or not source_file.strip():
        audit.error("edit_source_required", "edit.source_file must explicitly name the actual source.", stage="spec_validation")
    else:
        try:
            source = relative_input_path(input_dir, source_file)
            if source.suffix.casefold() not in (".svg", ".png", ".jpg", ".jpeg"):
                raise ValueError("unsupported edit source suffix")
        except Exception as exc:
            audit.error("edit_source_invalid", "edit.source_file is invalid: {}".format(_error_text(exc)), stage="spec_validation")
    operations = edit.get("operations", [])
    overlays = edit.get("overlays", [])
    if not isinstance(operations, list) or not isinstance(overlays, list):
        audit.error("edit_arrays_required", "edit.operations and edit.overlays must be arrays.", stage="spec_validation")
        return
    for index, operation in enumerate(operations):
        where = "edit.operations[{}]".format(index)
        if not isinstance(operation, Mapping):
            audit.error("edit_operation_schema", where + " must be an object.", stage="spec_validation")
            continue
        kind = operation.get("type", operation.get("op"))
        scientific_change = kind in ("set_text", "set_fill", "set_stroke", "set_marker", "delete")
        if scientific_change and operation.get("purpose") != "layout_only":
            _require_eid(operation.get("eid"), eids, where + "." + str(kind), audit)
    for index, overlay in enumerate(overlays):
        where = "edit.overlays[{}]".format(index)
        if not isinstance(overlay, Mapping):
            audit.error("edit_overlay_schema", where + " must be an object.", stage="spec_validation")
            continue
        scientific_change = overlay.get("type") in ("arrow", "inhibition") or bool(overlay.get("text"))
        if scientific_change and overlay.get("purpose") != "layout_only":
            _require_eid(overlay.get("eid"), eids, where, audit)


def _validate_canvas(spec: Mapping[str, Any], audit: Audit) -> List[str]:
    canvas = spec.get("canvas")
    if not isinstance(canvas, Mapping):
        audit.error("canvas_schema", "canvas must be an object.", stage="spec_validation")
        return []
    width, height, dpi = canvas.get("width"), canvas.get("height"), canvas.get("dpi")
    if not _finite_number(width) or not 640 <= float(width) <= 5000:
        audit.error("canvas_value_invalid", "canvas.width must be a finite number in 640..5000 CSS px.", stage="spec_validation")
    if not _finite_number(height) or not 400 <= float(height) <= 3000:
        audit.error("canvas_value_invalid", "canvas.height must be a finite number in 400..3000 CSS px.", stage="spec_validation")
    if not _finite_number(dpi) or not 72 <= float(dpi) <= 1200:
        audit.error("canvas_value_invalid", "canvas.dpi must be a finite number in 72..1200.", stage="spec_validation")
    if all(_finite_number(value) for value in (width, height, dpi)) and float(width) * float(height) * (float(dpi) / 96.0) ** 2 > 100_000_000:
        audit.error("canvas_pixel_budget", "Declared canvas/dpi exceeds the 100-megapixel export safety limit.", stage="spec_validation")
    if not isinstance(canvas.get("font_family"), str) or not canvas.get("font_family").strip():
        audit.error("canvas_font_required", "canvas.font_family must be explicitly declared.", stage="spec_validation")
    exports = canvas.get("exports")
    if not isinstance(exports, list) or not exports or any(item not in ("png", "pdf") for item in exports):
        audit.error("canvas_exports_invalid", "canvas.exports must be a non-empty list containing only png/pdf.", stage="spec_validation")
        return []
    return list(dict.fromkeys(exports))


def _validate_spec(spec: Mapping[str, Any], input_dir: Path, text_sources: Any, inventory: Any, audit: Audit) -> List[str]:
    if spec.get("schema_version") != "source-bound-ga/3.0":
        audit.error("spec_schema_version", "spec.schema_version must be source-bound-ga/3.0.", stage="spec_validation")
    mode = spec.get("mode")
    if mode not in ("abstract", "edit"):
        audit.error("spec_mode", "spec.mode must be abstract or edit.", stage="spec_validation")
    eids = _validate_evidence(spec, input_dir, text_sources, inventory, audit)
    if _is_inferred({key: value for key, value in spec.items() if key not in ("evidence", "uncertainties")}):
        audit.error("inferred_bypass_forbidden", "inferred status/metadata cannot replace explicit evidence or not_in_material review.", stage="spec_validation")
    exports = _validate_canvas(spec, audit)
    if mode == "abstract":
        _validate_abstract_spec(spec, eids, audit)
    elif mode == "edit":
        _validate_edit_spec(spec, input_dir, eids, audit)
    return exports


# ---------------------------------------------------------------------------
# Chart and SVG independent audits.


def _chart_request(panel: Mapping[str, Any]) -> Dict[str, Any]:
    request = copy.deepcopy(panel["chart"])
    request["data"] = copy.deepcopy(panel["chart"]["data"])
    for key in ("x_label", "y_label", "unit", "series_name"):
        if key in panel["chart"]:
            request["data"][key] = panel["chart"][key]
    return request


def _audit_chart_geometry(panel: Mapping[str, Any], resolution: Mapping[str, Any], figure_dir: Path, audit: Audit) -> None:
    """Verify final SVG marks against independently resolved numerical values."""
    pid = str(panel["id"])
    try:
        root = ET.parse(str(figure_dir / "figure.svg")).getroot()
        indexed: Dict[str, List[ET.Element]] = {}
        for element in root.iter():
            if element.get("id"):
                indexed.setdefault(element.get("id"), []).append(element)

        def one(identifier: str, expected_tag: str) -> ET.Element:
            matches = [node for node in indexed.get(identifier, []) if _local(node.tag) == expected_tag]
            if len(matches) != 1:
                raise ValueError("Expected one <{} id={}>, got {}".format(expected_tag, identifier, len(matches)))
            return matches[0]

        chart = panel["chart"]
        categories = resolution["categories"]
        series = resolution["series"]
        bar_scales: List[float] = []
        bar_baselines: List[float] = []
        for series_index, group in enumerate(series):
            line_points: List[Tuple[float, float, float]] = []
            for category_index, raw_value in enumerate(group["values"]):
                value = float(raw_value)
                if chart["type"] == "bar":
                    mark = one("chart-{}-bar-{}-{}".format(safe_id(pid), series_index, category_index), "rect")
                    y, height = float(mark.get("y")), float(mark.get("height"))
                    baseline = y + height if value >= 0 else y
                    bar_baselines.append(baseline)
                    if abs(value) > 1e-12:
                        bar_scales.append(height / abs(value))
                    elif abs(height) > 1e-6:
                        raise ValueError("Zero-valued bar has nonzero height")
                else:
                    mark = one("chart-{}-point-{}-{}".format(safe_id(pid), series_index, category_index), "circle")
                    line_points.append((float(mark.get("cx")), float(mark.get("cy")), value))
                if chart.get("show_values"):
                    label = one("chart-{}-value-{}-{}".format(safe_id(pid), series_index, category_index), "text")
                    expected = format(value, ".10g")
                    displayed = re.sub(r"\s+", "", "".join(label.itertext()))
                    if displayed != expected:
                        raise ValueError("Displayed value {} differs from resolved {}".format(displayed, expected))
            if chart["type"] == "line" and line_points:
                xs = [point[0] for point in line_points]
                if any(b <= a for a, b in zip(xs, xs[1:])):
                    raise ValueError("Line point x positions do not follow category order")
                values = [point[2] for point in line_points]
                mean_x = sum(values) / len(values)
                mean_y = sum(point[1] for point in line_points) / len(line_points)
                variance = sum((value - mean_x) ** 2 for value in values)
                if variance > 1e-18:
                    slope = sum((point[2] - mean_x) * (point[1] - mean_y) for point in line_points) / variance
                    if slope >= 0:
                        raise ValueError("Line y mapping must decrease as values increase")
                    intercept = mean_y - slope * mean_x
                    residual = max(abs(point[1] - (slope * point[2] + intercept)) for point in line_points)
                    if residual > 0.01:
                        raise ValueError("Line points are not a common affine mapping of source values")
                elif max(point[1] for point in line_points) - min(point[1] for point in line_points) > 0.01:
                    raise ValueError("Identical line values have different y positions")
        if chart["type"] == "bar" and bar_baselines:
            if max(bar_baselines) - min(bar_baselines) > 0.01:
                raise ValueError("Bars do not share a common zero baseline")
            if bar_scales:
                reference = sum(bar_scales) / len(bar_scales)
                if reference <= 0 or any(abs(scale - reference) > max(0.001, reference * 0.002) for scale in bar_scales):
                    raise ValueError("Bar heights are not proportional to resolved values")
        if resolution.get("error_kind", "none") != "none":
            one("chart-{}-error-definition".format(safe_id(pid)), "text")
        audit.details.setdefault("chart_geometry", {})[pid] = {
            "series": len(series), "categories": len(categories),
            "bar_scale_verified": chart["type"] == "bar" and bool(bar_scales),
            "line_affine_mapping_verified": chart["type"] == "line",
            "value_labels_verified": bool(chart.get("show_values")), "passed": True,
        }
    except Exception as exc:
        audit.error("chart_svg_geometry_mismatch", "Panel {}: {}".format(pid, _error_text(exc)), stage="chart_geometry_validation")


def _audit_charts(spec: Mapping[str, Any], input_dir: Path, figure_dir: Path, audit: Audit) -> None:
    path = figure_dir / "resolved_charts.json"
    try:
        rendered = read_json(path)
        if not isinstance(rendered, Mapping):
            raise ValueError("resolved_charts.json root must be an object")
    except Exception as exc:
        audit.error("resolved_charts_unreadable", _error_text(exc), stage="chart_validation")
        return
    comparisons = {}
    expected_panels = [panel for panel in spec.get("panels", []) if isinstance(panel, Mapping) and panel.get("kind") == "chart"]
    for panel in expected_panels:
        pid = panel.get("id")
        try:
            resolution = resolve_chart(_chart_request(panel), str(input_dir))
            resolution["source_file"] = panel["chart"]["data"]["file"]
            resolution["panel_id"] = pid
            resolution["chart_type"] = panel["chart"]["type"]
            digest = resolution_digest(resolution)
            if pid not in rendered or not isinstance(rendered[pid], Mapping):
                raise ValueError("renderer has no resolved chart for panel {!r}".format(pid))
            actual_wrapper = rendered[pid]
            actual = actual_wrapper.get("resolution")
            if not isinstance(actual, Mapping):
                raise ValueError("renderer resolution is missing for panel {!r}".format(pid))
            field_results = {}
            for field in ("categories", "series", "row_map"):
                equal = canonical_json(actual.get(field)) == canonical_json(resolution[field])
                field_results[field] = equal
                if not equal:
                    audit.error("chart_resolution_mismatch", "Panel {} {} differs from independent data.resolve_chart output.".format(pid, field), stage="chart_validation")
            actual_series = actual.get("series")
            if isinstance(actual_series, list) and any(not isinstance(series, Mapping) or "values" not in series for series in actual_series):
                audit.error("chart_values_missing", "Panel {} rendered series has no values.".format(pid), stage="chart_validation")
            digest_equal = actual_wrapper.get("digest") == digest
            field_results["digest"] = digest_equal
            if not digest_equal:
                audit.error("chart_digest_mismatch", "Panel {} digest differs from resolution_digest.".format(pid), stage="chart_validation")
            remaining_equal = canonical_json(actual) == canonical_json(resolution)
            field_results["complete_resolution"] = remaining_equal
            if not remaining_equal:
                audit.error("chart_complete_resolution_mismatch", "Panel {} complete independently resolved object differs from renderer output.".format(pid), stage="chart_validation")
            unit = resolution.get("unit", "")
            y_label = resolution.get("y_label", "")
            if not isinstance(unit, str) or not unit.strip():
                audit.warning(
                    "chart_unit_missing",
                    "Panel {} has no chart unit; the unit was not inferred. This case cannot be success.".format(pid),
                    stage="chart_validation", unit=True,
                )
            if not isinstance(y_label, str) or not y_label.strip():
                audit.warning(
                    "chart_y_label_missing",
                    "Panel {} has no y_label/unit-bearing axis description.".format(pid),
                    stage="chart_validation", unit=True,
                )
            _audit_chart_geometry(panel, resolution, figure_dir, audit)
            comparisons[str(pid)] = {"matches": field_results, "independent_digest": digest, "unit": unit, "y_label": y_label}
        except Exception as exc:
            audit.error("chart_re_resolution_failed", "Panel {}: {}".format(pid, _error_text(exc)), stage="chart_validation")
    rendered_ids = {str(key) for key in rendered}
    expected_ids = {str(panel.get("id")) for panel in expected_panels}
    for extra in sorted(rendered_ids - expected_ids):
        audit.error("chart_unexpected_resolution", "resolved_charts.json contains unexpected panel {}.".format(extra), stage="chart_validation")
    audit.details["charts"] = comparisons


def _local(tag: Any) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _css_length(value: Any) -> Optional[float]:
    """Return absolute CSS pixels using the same units accepted by the exporter."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = float(value)
        return number if math.isfinite(number) and number > 0 else None
    if not isinstance(value, str):
        return None
    match = re.fullmatch(
        r"\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*(px|in|cm|mm|q|pt|pc)?\s*",
        value, flags=re.IGNORECASE,
    )
    if not match:
        return None
    try:
        number = float(match.group(1))
    except ValueError:
        return None
    unit = (match.group(2) or "px").lower()
    factors = {"px": 1.0, "in": 96.0, "cm": 96.0 / 2.54, "mm": 96.0 / 25.4,
               "q": 96.0 / 101.6, "pt": 96.0 / 72.0, "pc": 16.0}
    converted = number * factors[unit]
    return converted if math.isfinite(converted) and converted > 0 else None


def _font_size(element: ET.Element) -> Optional[float]:
    raw = element.get("font-size")
    if not raw:
        style = element.get("style", "")
        match = re.search(r"(?:^|;)\s*font-size\s*:\s*([^;]+)", style, flags=re.IGNORECASE)
        raw = match.group(1).strip() if match else None
    if raw is None:
        return None
    match = re.match(r"^([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*(?:px)?$", raw.strip(), flags=re.IGNORECASE)
    if not match:
        return None
    try:
        value = float(match.group(1))
    except ValueError:
        return None
    return value if math.isfinite(value) and value > 0 else None


def _audit_svg(spec: Mapping[str, Any], figure_dir: Path, audit: Audit) -> Dict[str, Any]:
    svg_path = figure_dir / "figure.svg"
    summary: Dict[str, Any] = {}
    try:
        tree = ET.parse(str(svg_path))
        root = tree.getroot()
        if _local(root.tag) != "svg":
            raise ValueError("root element is not SVG")
    except Exception as exc:
        audit.error("svg_parse_failed", _error_text(exc), stage="svg_validation")
        return summary
    elements = list(root.iter())
    texts = [element for element in elements if _local(element.tag) == "text"]
    images = [element for element in elements if _local(element.tag) == "image"]
    if not texts:
        audit.error("svg_text_missing", "Final SVG has no <text>; a raster edit needs an overlay label or original SVG text.", stage="svg_validation")
    if spec.get("mode") == "abstract" and images:
        audit.error("abstract_image_forbidden", "Generated abstract contains {} <image> element(s); new abstract content must not be raster embedded.".format(len(images)), stage="svg_validation")
    occurrences: Dict[str, List[ET.Element]] = {}
    for element in elements:
        identifier = element.get("id")
        if identifier:
            occurrences.setdefault(identifier, []).append(element)
    duplicates = sorted(identifier for identifier, found in occurrences.items() if len(found) > 1)
    if duplicates:
        audit.error("svg_duplicate_ids", "Final SVG has duplicate ids: {}".format(duplicates), stage="svg_validation", duplicate_ids=duplicates)
    try:
        content = read_json(figure_dir / "content_map.json")
        entries = content.get("entries") if isinstance(content, Mapping) else None
        if not isinstance(entries, list):
            raise ValueError("content_map.entries is not an array")
        missing = []
        for entry in entries:
            identifier = entry.get("svg_id") if isinstance(entry, Mapping) else None
            if not isinstance(identifier, str) or len(occurrences.get(identifier, [])) != 1:
                missing.append(identifier)
        if missing:
            audit.error("content_map_svg_mismatch", "Mapped figure_id/svg_id values must each occur exactly once in final SVG: {}".format(missing), stage="svg_validation")
        summary["mapped_id_count"] = len(entries)
    except Exception as exc:
        audit.error("content_map_unreadable", _error_text(exc), stage="svg_validation")
    # Verify local links and marker targets wherever XML attributes/styles expose them.
    broken_links = []
    broken_markers = []
    url_pattern = re.compile(r"url\(\s*['\"]?#([^\s)'\"]+)['\"]?\s*\)")
    for element in elements:
        tag = _local(element.tag)
        for attribute, raw_value in element.attrib.items():
            name = _local(attribute)
            value = str(raw_value)
            if name == "href" and value.startswith("#") and value[1:] not in occurrences:
                broken_links.append(value)
            for target in url_pattern.findall(value):
                if target not in occurrences:
                    broken_links.append("url(#" + target + ")")
                if name in ("marker", "marker-start", "marker-mid", "marker-end") and (
                    target not in occurrences or _local(occurrences[target][0].tag) != "marker"
                ):
                    broken_markers.append(target)
            if name.startswith("marker") and value.startswith("url("):
                for target in url_pattern.findall(value):
                    if target not in occurrences or _local(occurrences[target][0].tag) != "marker":
                        broken_markers.append(target)
        if tag == "style":
            for target in url_pattern.findall("".join(element.itertext())):
                if target not in occurrences:
                    broken_links.append("url(#" + target + ")")
    if broken_links or broken_markers:
        audit.error("svg_broken_references", "Broken local links/markers: links={}, markers={}".format(sorted(set(broken_links)), sorted(set(broken_markers))), stage="svg_validation")
    width, height = _css_length(root.get("width")), _css_length(root.get("height"))
    viewbox = root.get("viewBox", "")
    viewbox_parts = [part for part in re.split(r"[\s,]+", viewbox.strip()) if part]
    viewbox_numbers = None
    try:
        values = [float(part) for part in viewbox_parts]
        if len(values) == 4 and all(math.isfinite(value) for value in values) and values[2] > 0 and values[3] > 0:
            viewbox_numbers = values
    except ValueError:
        pass
    if width is None or height is None or viewbox_numbers is None:
        audit.error("svg_canvas_invalid", "Final SVG must have positive absolute px/numeric width, height, and a finite four-number viewBox.", stage="svg_validation")
    if spec.get("mode") == "abstract":
        declared_canvas = spec.get("canvas", {})
        expected_width, expected_height = declared_canvas.get("width"), declared_canvas.get("height")
        if width != expected_width or height != expected_height or (
            viewbox_numbers and viewbox_numbers[2:] != [expected_width, expected_height]
        ):
            audit.error(
                "svg_canvas_mismatch",
                "Abstract final SVG canvas/viewBox does not match the declared {}x{}.".format(expected_width, expected_height),
                stage="svg_validation",
            )
    sizes = [size for size in (_font_size(element) for element in texts) if size is not None]
    families = sorted({element.get("font-family") for element in texts if element.get("font-family")})
    if spec.get("mode") == "abstract":
        missing_family = [element.get("id") for element in texts if not element.get("font-family")]
        if missing_family:
            audit.error("svg_font_declaration_missing", "Abstract text elements lack explicit font-family: {}".format(missing_family), stage="svg_validation")
    elif not families:
        audit.warning("svg_font_declaration_unobserved", "No direct text font-family declaration was found; inherited/CSS fonts may require manual inspection.", stage="svg_validation")
    summary.update({
        "parseable": True,
        "text_count": len(texts),
        "image_count": len(images),
        "width": width,
        "height": height,
        "viewBox": viewbox_numbers,
        "font_families_declared": families,
        "minimum_observed_font_size_px": min(sizes) if sizes else None,
        "font_size_measurement_count": len(sizes),
        "broken_link_count": len(set(broken_links)),
        "broken_marker_count": len(set(broken_markers)),
    })
    if spec.get("mode") == "abstract" and sizes and min(sizes) < 11:
        audit.error("svg_font_below_minimum", "Observed font size {} px is below the renderer minimum 11 px.".format(min(sizes)), stage="svg_validation")
    try:
        layout = read_json(figure_dir / "layout.json")
        if not isinstance(layout, Mapping):
            raise ValueError("layout root is not an object")
        warnings = layout.get("warnings", [])
        truncated = layout.get("truncated", [])
        if not isinstance(warnings, list) or not isinstance(truncated, list):
            raise ValueError("layout warnings/truncated must be arrays")
        for message in warnings:
            if "dense horizontally" in str(message).lower() or "dense vertically" in str(message).lower():
                audit.error("layout_overlap_risk", str(message), stage="svg_validation")
            else:
                audit.warning("layout_warning", str(message), stage="svg_validation")
        if truncated:
            audit.error("svg_text_truncated", "Final SVG contains {} truncated text record(s).".format(len(truncated)), stage="svg_validation", truncated=truncated)
        summary["layout_warnings"] = warnings
        summary["truncated"] = truncated
        summary["declared_render_policy"] = layout.get("render_policy")
        if spec.get("mode") == "abstract" and not isinstance(layout.get("render_policy"), Mapping):
            audit.error("minimum_font_policy_missing", "layout.json does not record minimum font policies.", stage="svg_validation")
    except Exception as exc:
        audit.error("layout_unreadable", _error_text(exc), stage="svg_validation")
    # Confirm dashed geometry, not only the spec's putative boolean.
    if spec.get("mode") == "abstract":
        for panel in spec.get("panels", []):
            if not isinstance(panel, Mapping):
                continue
            for edge in panel.get("edges", []) if isinstance(panel.get("edges"), list) else []:
                if not isinstance(edge, Mapping) or not edge.get("putative"):
                    continue
                identifier = "edge-{}-{}".format(safe_id(panel.get("id")), safe_id(edge.get("id")))
                groups = occurrences.get(identifier, [])
                dashed = any(
                    _local(descendant.tag) in ("line", "path", "polyline")
                    and (descendant.get("stroke-dasharray") or "").strip() not in ("", "none")
                    for group in groups for descendant in group.iter()
                )
                if not dashed:
                    audit.error("putative_svg_not_dashed", "Putative/related edge {} has no dashed final SVG geometry.".format(identifier), stage="svg_validation")
    audit.details["svg"] = summary
    return summary


# ---------------------------------------------------------------------------
# Edit provenance and preservation.


def _audit_edit(spec: Mapping[str, Any], input_dir: Path, figure_dir: Path, render_report: Mapping[str, Any], audit: Audit) -> Dict[str, Any]:
    result: Dict[str, Any] = {}
    if spec.get("mode") != "edit":
        return result
    try:
        layout = read_json(figure_dir / "layout.json")
        changes = read_json(figure_dir / "change_records.json")
        if not isinstance(layout, Mapping) or not isinstance(changes, list):
            raise ValueError("layout/change_records have invalid roots")
    except Exception as exc:
        audit.error("edit_audit_unreadable", _error_text(exc), stage="edit_validation")
        return result
    edit = spec["edit"]
    declared_source = edit["source_file"]
    actual_source = layout.get("source_file")
    if actual_source != declared_source:
        audit.error("edit_source_mismatch", "Actual processed source {!r} differs from spec.edit.source_file {!r}.".format(actual_source, declared_source), stage="edit_validation")
    try:
        source_path = relative_input_path(input_dir, declared_source)
        source_hash = sha256_file(source_path)
        if layout.get("source_sha256") != source_hash:
            audit.error("edit_source_hash_mismatch", "Recorded source sha256 differs from the actual edit source.", stage="edit_validation")
        result.update({"source_file": declared_source, "source_sha256": source_hash})
    except Exception as exc:
        audit.error("edit_source_unavailable", _error_text(exc), stage="edit_validation")
    operations = edit.get("operations", [])
    indexed = [record for record in changes if isinstance(record, Mapping) and "operation_index" in record and record.get("operation") != "overlay"]
    by_index = {record.get("operation_index"): record for record in indexed}
    if len(indexed) != len(operations) or set(by_index) != set(range(len(operations))):
        audit.error("edit_operation_records_incomplete", "Expected one successful change record per declared operation; got {} records for {} operations.".format(len(indexed), len(operations)), stage="edit_validation")
    for index, operation in enumerate(operations):
        record = by_index.get(index)
        if record is None:
            continue
        if record.get("target") != operation.get("target", operation.get("target_id", operation.get("id"))):
            audit.error("edit_operation_target_mismatch", "Operation {} record target differs from spec.".format(index), stage="edit_validation")
        if record.get("operation") != operation.get("type", operation.get("op")):
            audit.error("edit_operation_type_mismatch", "Operation {} record type differs from spec.".format(index), stage="edit_validation")
        if not record.get("before_xml_sha256") or (record.get("operation") != "delete" and not record.get("after_xml_sha256")):
            audit.error("edit_operation_not_evidence_of_success", "Operation {} lacks before/after semantic hashes.".format(index), stage="edit_validation")
        if record.get("operation") == "set_text":
            try:
                svg_root = ET.parse(str(figure_dir / "figure.svg")).getroot()
                targets = [node for node in svg_root.iter() if node.get("id") == operation.get("target", operation.get("target_id", operation.get("id")))]
                actual_text = re.sub(r"\s+", " ", "".join(targets[0].itertext())).strip() if len(targets) == 1 else None
                expected_text = re.sub(r"\s+", " ", str(operation.get("text", ""))).strip()
                if actual_text != expected_text:
                    raise ValueError("Final visible target text does not equal set_text.text")
            except Exception as exc:
                audit.error("set_text_visible_result_mismatch", "Operation {}: {}".format(index, _error_text(exc)), stage="edit_validation")
    source_mode = render_report.get("source_mode", layout.get("source_mode"))
    preservation = layout.get("preservation")
    if source_mode == "svg":
        if not isinstance(preservation, Mapping) or preservation.get("violation_count") != 0:
            count = preservation.get("violation_count") if isinstance(preservation, Mapping) else "unavailable"
            audit.error("edit_preservation_violation", "Edit preservation violations must be zero; got {}.".format(count), stage="edit_validation")
    elif source_mode == "raster":
        if not isinstance(preservation, Mapping) or preservation.get("original_bytes_embedded_base64") is not True:
            audit.error("raster_preservation_unrecorded", "Raster edit does not record lossless original-byte embedding.", stage="edit_validation")
        if operations:
            audit.error("raster_svg_operations_forbidden", "Raster edit cannot apply id-targeted SVG source operations.", stage="edit_validation")
        # Independently decode the delivered base layer rather than trusting the
        # renderer's preservation boolean.  The decoded bytes must equal the
        # actual source PNG/JPEG byte-for-byte and carry the expected MIME type.
        try:
            svg_root = ET.parse(str(figure_dir / "figure.svg")).getroot()
            bases = [node for node in svg_root.iter() if _local(node.tag) == "image" and node.get("id") == "source-bitmap"]
            if len(bases) != 1:
                raise ValueError("Expected exactly one image#source-bitmap base layer")
            href = next((value for key, value in bases[0].attrib.items() if _local(key) == "href" and value), "")
            match = re.fullmatch(r"data:(image/(?:png|jpeg));base64,([A-Za-z0-9+/=\r\n]+)", href)
            if not match:
                raise ValueError("source-bitmap href is not a PNG/JPEG base64 data URI")
            expected_mime = "image/png" if Path(declared_source).suffix.casefold() == ".png" else "image/jpeg"
            if match.group(1) != expected_mime:
                raise ValueError("Embedded MIME {} does not match source {}".format(match.group(1), expected_mime))
            payload = base64.b64decode(re.sub(r"\s+", "", match.group(2)), validate=True)
            source_payload = relative_input_path(input_dir, declared_source).read_bytes()
            embedded_hash = hashlib.sha256(payload).hexdigest()
            if payload != source_payload or embedded_hash != source_hash:
                raise ValueError("Decoded base-layer bytes differ from the actual source image")
            result["independent_raster_byte_check"] = {"passed": True, "bytes": len(payload), "sha256": embedded_hash, "mime": expected_mime}
        except Exception as exc:
            audit.error("raster_byte_preservation_failed", _error_text(exc), stage="edit_validation")
    else:
        audit.error("edit_source_mode_unknown", "Rendered edit source_mode is not svg/raster.", stage="edit_validation")
    result.update({
        "source_mode": source_mode,
        "declared_operations": len(operations),
        "successful_operation_records": len(indexed),
        "preservation": preservation,
    })
    audit.details["edit"] = result
    return result


# ---------------------------------------------------------------------------
# Export and byte reproducibility checks.


def _png_ihdr(path: Path) -> Tuple[int, int]:
    with path.open("rb") as handle:
        header = handle.read(24)
    if len(header) != 24 or header[:8] != b"\x89PNG\r\n\x1a\n" or header[12:16] != b"IHDR":
        raise ValueError("invalid PNG signature/IHDR")
    return struct.unpack(">II", header[16:24])


def _read_export_report(figure_dir: Path, returned: Any) -> Dict[str, Any]:
    path = figure_dir / "export_report.json"
    try:
        report = read_json(path)
        if not isinstance(report, dict):
            raise ValueError("export_report.json root must be an object")
        canonical_json(report)
        return report
    except Exception:
        if isinstance(returned, dict):
            return returned
        raise


def _audit_exports(spec: Mapping[str, Any], figure_dir: Path, report: Mapping[str, Any], requested: Sequence[str], audit: Audit) -> None:
    formats = report.get("formats")
    verification: Dict[str, Any] = {}
    if not isinstance(formats, Mapping):
        audit.error("export_report_formats_missing", "export_report.json has no formats object.", stage="export_validation")
        formats = {}
    if report.get("success") is not True:
        audit.error("export_report_not_success", "Exporter did not report complete success for all requested formats.", stage="export_validation")
    for fmt in requested:
        item = formats.get(fmt)
        path = figure_dir / ("figure." + fmt)
        local: Dict[str, Any] = {"requested": True, "file_exists": path.is_file()}
        if not isinstance(item, Mapping) or item.get("success") is not True:
            message = item.get("error") if isinstance(item, Mapping) else "format report missing"
            audit.error("required_export_failed", "Requested {} export was not successful: {}".format(fmt, message), stage="export_validation")
            verification[fmt] = local
            verification[fmt]["success"] = False
            continue
        if not path.is_file() or path.stat().st_size <= 0:
            audit.error("required_export_missing", "Successful {} report has no real non-empty output file.".format(fmt), stage="export_validation")
            verification[fmt] = local
            verification[fmt]["success"] = False
            continue
        actual = item.get("actual") if isinstance(item.get("actual"), Mapping) else {}
        if fmt == "png":
            try:
                dimensions = _png_ihdr(path)
                target = report.get("target_pixels") if isinstance(report.get("target_pixels"), Mapping) else {}
                expected = (target.get("width"), target.get("height"))
                local["actual_pixels"] = list(dimensions)
                local["target_pixels"] = list(expected)
                if dimensions != expected:
                    audit.error("png_actual_pixels_mismatch", "PNG IHDR {} does not match export target {}.".format(dimensions, expected), stage="export_validation")
                if actual and (actual.get("width"), actual.get("height")) != dimensions:
                    audit.error("png_reported_pixels_mismatch", "PNG export actual dimensions differ from independent IHDR.", stage="export_validation")
            except Exception as exc:
                audit.error("png_header_invalid", _error_text(exc), stage="export_validation")
            dpi = actual.get("dpi")
            local["actual_dpi"] = dpi
            if dpi is None:
                audit.warning("png_dpi_metadata_unavailable", "Actual PNG DPI metadata is unavailable; requested DPI was not misreported as actual.", stage="export_validation")
            elif (
                not isinstance(dpi, (list, tuple)) or len(dpi) != 2
                or not all(_finite_number(value) and float(value) > 0 for value in dpi)
                or any(abs(float(value) - float(spec["canvas"]["dpi"])) > max(1.0, float(spec["canvas"]["dpi"]) * 0.01) for value in dpi)
            ):
                audit.error("png_actual_dpi_mismatch", "Actual PNG DPI {} is invalid or differs materially from requested {}.".format(dpi, spec["canvas"]["dpi"]), stage="export_validation")
            ratio = actual.get("nonwhite_ratio")
            local["nonwhite_ratio"] = ratio
            if ratio is None:
                audit.warning("png_blank_check_unavailable", "PNG nonwhite ratio could not be measured; blankness is not guessed.", stage="export_validation")
            elif not _finite_number(ratio) or not 0 <= float(ratio) <= 1:
                audit.error("png_blank_metric_invalid", "PNG nonwhite_ratio is invalid.", stage="export_validation")
            elif float(ratio) == 0:
                audit.error("png_blank", "Requested PNG appears blank (nonwhite pixel ratio zero).", stage="export_validation")
        else:
            try:
                with path.open("rb") as handle:
                    valid_header = handle.read(5) == b"%PDF-"
            except OSError as exc:
                valid_header = False
                audit.error("pdf_read_failed", _error_text(exc), stage="export_validation")
            local["valid_header"] = valid_header
            if not valid_header:
                audit.error("pdf_header_invalid", "Requested PDF lacks a valid %PDF- header.", stage="export_validation")
            pages = actual.get("page_count")
            local["actual_page_count"] = pages
            if pages is None:
                audit.warning("pdf_page_count_unavailable", "PDF page count could not be measured by the available exporter validators.", stage="export_validation")
            elif pages != 1:
                audit.error("pdf_page_count_invalid", "Requested PDF must have exactly one page; got {}.".format(pages), stage="export_validation")
            local["actual_page_size_points"] = actual.get("page_size_points")
        local["success"] = not any(error["stage"] == "export_validation" and fmt in error["message"].lower() for error in audit.errors)
        local["sha256"] = sha256_file(path)
        verification[fmt] = local
    preview_path = figure_dir / "preview_pdf.png"
    if "png" in requested and "pdf" in requested and preview_path.is_file() and (figure_dir / "figure.png").is_file():
        try:
            from PIL import Image, ImageChops, ImageStat  # type: ignore
            with Image.open(str(figure_dir / "figure.png")) as png_image, Image.open(str(preview_path)) as pdf_image:
                reference = png_image.convert("RGB")
                rendered_pdf = pdf_image.convert("RGB").resize(reference.size, Image.Resampling.LANCZOS)
                stat = ImageStat.Stat(ImageChops.difference(reference, rendered_pdf))
                mae = sum(stat.mean) / 3.0
                verification["pdf_png_content_comparison"] = {
                    "method": "PDF preview resized to PNG dimensions; RGB mean absolute error",
                    "rgb_mae_0_to_255": mae,
                    "maximum_allowed": 12.0,
                }
                if mae > 12.0:
                    audit.error("pdf_png_content_mismatch", "Rendered PDF preview differs materially from PNG (RGB MAE {:.3f}).".format(mae), stage="export_validation")
        except ImportError:
            audit.warning("pdf_png_comparison_unavailable", "Pillow is unavailable; PDF/PNG visual consistency was not image-compared.", stage="export_validation")
        except Exception as exc:
            audit.error("pdf_png_comparison_failed", _error_text(exc), stage="export_validation")
    audit.details["exports"] = verification


def _remove_stale_outputs(directory: Path, names: Iterable[str]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for name in names:
        path = directory / name
        if path.is_file():
            path.unlink()


def _copy_deliverables(spec_path: Path, figure_dir: Path, output_dir: Path) -> None:
    copy_sources = {
        "content_map.json": figure_dir / "content_map.json",
        "export_report.json": figure_dir / "export_report.json",
        "spec.json": spec_path,
        "change_records.json": figure_dir / "change_records.json",
        "figure.svg": figure_dir / "figure.svg",
        "figure.png": figure_dir / "figure.png",
        "figure.pdf": figure_dir / "figure.pdf",
        "figure_gray.png": figure_dir / "figure_gray.png",
        "preview_pdf.png": figure_dir / "preview_pdf.png",
    }
    for name, source in copy_sources.items():
        destination = output_dir / name
        if source.is_file():
            shutil.copyfile(str(source), str(destination))
        elif destination.is_file():
            destination.unlink()


def _deliverable_records(output_dir: Path) -> List[Dict[str, Any]]:
    names = list(DELIVERY_FILES) + ["result.md", "run_record.json"]
    records = []
    for name in names:
        path = output_dir / name
        if path.is_file():
            records.append(artifact_record(path, output_dir))
    return records


# ---------------------------------------------------------------------------
# Output-contract mapping.  Aliases are deliberately closed and exact.


ALIASES: Dict[str, Tuple[str, ...]] = {
    "editable_source": ("editable_source", "editable_svg", "source_svg", "figure_svg", "edited_svg"),
    "export_artifact": ("export_artifact", "export_artifacts", "exported_files", "figure_exports"),
    "content_map": ("content_map", "content_mapping"),
    "compliance_checks": ("compliance_checks", "checks", "check_report"),
    "exceptions": ("exceptions", "errors"),
    "sources": ("sources",),
    "evidence": ("evidence",),
    "uncertainties": ("uncertainties",),
    "change_records": ("change_records",),
    "edit_report": ("edit_report",),
    "human_confirm": ("human_confirm",),
}
REVERSE_ALIASES = {alias: canonical for canonical, aliases in ALIASES.items() for alias in aliases}


def _contract_required(descriptor: Any) -> bool:
    if isinstance(descriptor, Mapping):
        if descriptor.get("required") is False or descriptor.get("optional") is True:
            return False
    return True


def _file_descriptor(output_dir: Path, name: str, structure: Optional[str] = None) -> Optional[Dict[str, Any]]:
    path = output_dir / name
    if not path.is_file():
        return None
    value = artifact_record(path, output_dir)
    if structure is not None:
        value["structure"] = structure
    return value


def _contract_context(
    output_dir: Path,
    result: Mapping[str, Any],
    requested_exports: Sequence[str],
    export_report: Mapping[str, Any],
    raster_base: bool,
) -> Dict[str, Any]:
    export_values = []
    for fmt in requested_exports:
        name = "figure." + fmt
        item = export_report.get("formats", {}).get(fmt, {}) if isinstance(export_report.get("formats"), Mapping) else {}
        if (output_dir / name).is_file() and isinstance(item, Mapping) and item.get("success") is True:
            descriptor = _file_descriptor(output_dir, name)
            if descriptor:
                descriptor.update({"format": fmt, "actual": item.get("actual", {})})
                export_values.append(descriptor)
    editable_structure = (
        "Layered/structured SVG XML; original raster bytes are embedded and only overlays are editable; the raster base is not vectorized."
        if raster_base else
        "Structured SVG XML with addressable elements; editable vector/source content. No claim is made about converting external raster resources to vectors."
    )
    return {
        "editable_source": _file_descriptor(output_dir, "figure.svg", editable_structure),
        "export_artifact": export_values,
        "content_map": _file_descriptor(output_dir, "content_map.json", "Content-to-SVG-id/source mapping"),
        "compliance_checks": _file_descriptor(output_dir, "checks.json", "Independent orchestration audit report"),
        "exceptions": result.get("exceptions", []),
        "sources": result.get("sources", []),
        "evidence": result.get("evidence", []),
        "uncertainties": result.get("uncertainties", []),
        "change_records": result.get("change_records", []),
        "edit_report": _file_descriptor(output_dir, "change_records.json", "Source and per-operation edit/preservation record"),
        "human_confirm": result.get("human_confirm", []),
    }


def _map_contract(
    case: Mapping[str, Any],
    spec: Mapping[str, Any],
    result: Dict[str, Any],
    output_dir: Path,
    requested_exports: Sequence[str],
    export_report: Mapping[str, Any],
    raster_base: bool,
    audit: Audit,
    *,
    refresh_only: bool = False,
) -> None:
    contract = case.get("output_contract", {})
    if not isinstance(contract, Mapping):
        if not refresh_only:
            audit.error("output_contract_schema", "case.output_contract must be an object; the original value is preserved.", stage="contract_mapping")
        contract = {}
    explicit = spec.get("contract_values", {})
    if not isinstance(explicit, Mapping):
        if not refresh_only:
            audit.error("contract_values_schema", "spec.contract_values must be an object when supplied.", stage="contract_mapping")
        explicit = {}
    context = _contract_context(output_dir, result, requested_exports, export_report, raster_base)
    mapped: Dict[str, Any] = {}
    for field, descriptor in contract.items():
        if not isinstance(field, str):
            continue
        canonical = REVERSE_ALIASES.get(field)
        if field in explicit:
            value = copy.deepcopy(explicit[field])
            origin = "spec.contract_values"
        elif canonical is not None:
            value = copy.deepcopy(context[canonical])
            origin = canonical
        else:
            value = None
            origin = "unknown"
            if not refresh_only:
                audit.error(
                    "unknown_output_contract_field",
                    "Unknown output_contract top-level field {!r} is null. Agent must explicitly provide this exact field in spec.contract_values; fuzzy matching is forbidden.".format(field),
                    stage="contract_mapping", field=field,
                )
        if field in FIXED_RESULT_FIELDS and field not in ALIASES and field not in REVERSE_ALIASES:
            if not refresh_only:
                audit.error("reserved_output_contract_field", "Contract field {!r} collides with a fixed result field and cannot replace it.".format(field), stage="contract_mapping")
        mapped[field] = {"value": value, "origin": origin, "descriptor": descriptor}
    if not refresh_only:
        for field, item in mapped.items():
            if _contract_required(item["descriptor"]) and not _nonempty(item["value"]):
                audit.error(
                    "required_contract_field_empty",
                    "Required output_contract field {!r} is empty/null; status cannot be success.".format(field),
                    stage="contract_mapping", field=field,
                )
    # exceptions/compliance mappings must include errors found during this pass.
    result["exceptions"] = audit.exception_strings()
    result["checks"] = audit.as_dict()
    context = _contract_context(output_dir, result, requested_exports, export_report, raster_base)
    values = {}
    for field, item in mapped.items():
        if item["origin"] == "spec.contract_values" or item["origin"] == "unknown":
            value = item["value"]
        else:
            value = copy.deepcopy(context[item["origin"]])
        values[field] = value
    result["result"] = values
    for field, value in values.items():
        if field not in FIXED_RESULT_FIELDS or field in REVERSE_ALIASES:
            # Fixed canonical fields already carry the same value; do not allow a
            # colliding reserved key to corrupt case_id/status/result, etc.
            if field not in FIXED_RESULT_FIELDS:
                result[field] = value
    for canonical in ALIASES:
        if canonical in contract:
            result[canonical] = values[canonical]


# ---------------------------------------------------------------------------
# Result assembly and CLI.


def _base_full_result(case: Mapping[str, Any], status: str, reason: str) -> Dict[str, Any]:
    result = base_result(dict(case), status=status, reason=reason)
    result.update({
        "human_confirm": [],
        "checks": {"errors": [], "warnings": [], "error_count": 0, "warning_count": 0},
        "export_report": {},
        "capabilities": {},
        "limitations": [],
        "reproducibility": {},
    })
    write_values = result.get("result", {})
    if isinstance(write_values, Mapping):
        for field in write_values:
            if field not in FIXED_RESULT_FIELDS:
                result[field] = None
    return result


def _source_records(inventory: Any, spec: Mapping[str, Any], input_dir: Path) -> List[Dict[str, Any]]:
    records = []
    seen = set()
    for item in _inventory_files(inventory).values():
        name = item.get("file")
        if name and item.get("processed", True):
            records.append({"source_file": name, "sha256": item.get("sha256")})
            seen.add(name)
    candidates = []
    if isinstance(spec.get("evidence"), Mapping):
        candidates.extend(item.get("source_file") for item in spec["evidence"].values() if isinstance(item, Mapping))
    if isinstance(spec.get("edit"), Mapping):
        candidates.append(spec["edit"].get("source_file"))
    for panel in spec.get("panels", []) if isinstance(spec.get("panels"), list) else []:
        if isinstance(panel, Mapping) and isinstance(panel.get("chart"), Mapping) and isinstance(panel["chart"].get("data"), Mapping):
            candidates.append(panel["chart"]["data"].get("file"))
    for name in candidates:
        if not isinstance(name, str) or name in seen:
            continue
        try:
            path = relative_input_path(input_dir, name)
        except Exception:
            continue
        records.append({"source_file": name, "sha256": sha256_file(path)})
        seen.add(name)
    return records


def _evidence_records(spec: Mapping[str, Any]) -> List[Dict[str, Any]]:
    evidence = spec.get("evidence", {})
    if not isinstance(evidence, Mapping):
        return []
    return [
        {"eid": str(eid), **copy.deepcopy(dict(item))}
        for eid, item in evidence.items() if isinstance(item, Mapping)
    ]


def _markdown_summary(result: Mapping[str, Any], output_dir: Path) -> str:
    checks = result.get("checks", {})
    errors = checks.get("errors", []) if isinstance(checks, Mapping) else []
    warnings = checks.get("warnings", []) if isinstance(checks, Mapping) else []
    lines = [
        "# Graphical abstract run result",
        "",
        "- Case: `{}`".format(result.get("case_id")),
        "- Status: **{}**".format(result.get("status")),
        "- Reason: {}".format(result.get("status_reason")),
        "- Errors: {}".format(len(errors)),
        "- Warnings: {}".format(len(warnings)),
        "",
        "## Capabilities and limitations",
        "",
        "```json",
        json.dumps({"capabilities": result.get("capabilities"), "limitations": result.get("limitations")}, ensure_ascii=False, indent=2, allow_nan=False),
        "```",
        "",
        "## Errors",
        "",
    ]
    if errors:
        lines.extend("- [{}] {}".format(item.get("code"), item.get("message")) for item in errors)
    else:
        lines.append("- None")
    lines.extend(["", "## Warnings", ""])
    if warnings:
        lines.extend("- [{}] {}".format(item.get("code"), item.get("message")) for item in warnings)
    else:
        lines.append("- None")
    lines.extend(["", "## Artifacts", ""])
    for item in result.get("artifacts", []):
        if item.get("path") == "result.md":
            lines.append("- `result.md` — its live SHA256 is recorded in `result.json`; no self-referential hash is embedded here.")
        else:
            lines.append("- `{}` — {} bytes — SHA256 `{}`".format(item.get("path"), item.get("bytes"), item.get("sha256")))
    if not result.get("artifacts"):
        lines.append("- No deliverable artifacts were produced.")
    lines.extend(["", "## Reproducibility", "", "```json", json.dumps(result.get("reproducibility"), ensure_ascii=False, indent=2, allow_nan=False), "```", ""])
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--case", required=True)
    parser.add_argument("--input", required=True)
    parser.add_argument("--work", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--spec", required=True)
    parser.add_argument("--timeout-seconds", type=float, default=780.0)
    return parser


def run_case(args: argparse.Namespace) -> int:
    started_wall = _utc_now()
    output_dir = Path(args.output).expanduser()
    work_dir = Path(args.work).expanduser()
    input_dir = Path(args.input).expanduser()
    case_path = Path(args.case).expanduser()
    spec_path = Path(args.spec).expanduser()
    output_dir.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)
    case: Dict[str, Any] = {}
    startup_error = None
    try:
        case = _read_case(case_path)
    except Exception as exc:
        startup_error = _error_text(exc)
    # The durable common.base_result stub is the first case/output operation after
    # parsing the case itself; no task/spec/render/export work precedes it.
    initial = _base_full_result(case, "partial", "Case processing has not completed; this is a startup partial stub.")
    write_json(output_dir / "result.json", initial)

    audit = Audit()
    recorder = Recorder(audit)
    try:
        deadline = Deadline(args.timeout_seconds)
    except Exception as exc:
        deadline = Deadline(780.0)
        audit.error("timeout_argument_invalid", _error_text(exc), stage="startup")
    if startup_error:
        audit.error("case_parse_failed", startup_error, stage="startup")
    _remove_stale_outputs(output_dir, DELIVERY_FILES)
    inventory: Any = None
    text_sources: Any = None
    spec: Dict[str, Any] = {}
    requested_exports: List[str] = []
    render_report: Dict[str, Any] = {}
    export_report: Dict[str, Any] = {}
    raster_base = False
    figure_dir = work_dir / "figure"

    def load_materials() -> None:
        nonlocal inventory, text_sources
        inventory_path = work_dir / "input_inventory.json"
        if not inventory_path.is_file():
            audit.error(
                "inventory_missing",
                "work/input_inventory.json is missing. Run prepare.py before run_case.py; this orchestrator prioritizes already-prepared materials and does not silently regenerate them.",
                stage="material_validation",
            )
        else:
            inventory = read_json(inventory_path)
            if not isinstance(inventory, dict):
                raise ValueError("input_inventory.json root must be an object")
        sources_path = work_dir / "text_sources.json"
        if sources_path.is_file():
            text_sources = read_json(sources_path)
        else:
            text_sources = None
    recorder.run("material_validation", load_materials, reserve_for_export=True, deadline=deadline)

    def load_and_validate_spec() -> None:
        nonlocal spec, requested_exports
        if startup_error:
            raise ValueError("Cannot process spec because case.json startup parsing failed")
        spec = _read_spec(spec_path)
        if spec.get("case_id") != case_identifier(case):
            audit.error(
                "case_id_mismatch",
                "spec.case_id {!r} does not match case.json case_id {!r}.".format(spec.get("case_id"), case_identifier(case)),
                stage="spec_validation",
            )
        requested_exports = _validate_spec(spec, input_dir, text_sources, inventory, audit)
        if not requested_exports:
            # Preserve a conservative attempted default only for export auditing;
            # an invalid canvas still guarantees non-success.
            canvas = spec.get("canvas", {})
            candidate = canvas.get("exports", []) if isinstance(canvas, Mapping) else []
            requested_exports = [item for item in candidate if item in ("png", "pdf")] if isinstance(candidate, list) else []
    recorder.run("spec_validation", load_and_validate_spec, reserve_for_export=True, deadline=deadline)

    # Remove exporter products from earlier runs so a failed export can never be
    # represented by a stale file.  Renderer XML/JSON files are atomically replaced.
    if spec:
        _remove_stale_outputs(figure_dir, ("figure.png", "figure.pdf", "figure_gray.png", "preview_pdf.png", "export_report.json"))

    def render_primary() -> None:
        nonlocal render_report
        if not spec or startup_error:
            raise ValueError("A readable case and spec are required before rendering")
        render_report = build_figure(spec, str(input_dir), str(work_dir))
        if not isinstance(render_report, dict):
            raise ValueError("render.build_figure did not return a report object")
    recorder.run("render", render_primary, reserve_for_export=True, deadline=deadline)

    svg_exists = bool(render_report) and (figure_dir / "figure.svg").is_file()
    if svg_exists:
        recorder.run("chart_validation", lambda: _audit_charts(spec, input_dir.resolve(), figure_dir, audit), reserve_for_export=True, deadline=deadline)
        recorder.run("svg_validation", lambda: _audit_svg(spec, figure_dir, audit), reserve_for_export=True, deadline=deadline)
        recorder.run("edit_validation", lambda: _audit_edit(spec, input_dir.resolve(), figure_dir, render_report, audit), reserve_for_export=True, deadline=deadline)
        raster_base = spec.get("mode") == "edit" and render_report.get("source_mode") == "raster"

    def export_primary() -> None:
        nonlocal export_report
        if not svg_exists:
            raise ValueError("Export skipped because no rendered figure.svg exists")
        if not requested_exports:
            raise ValueError("No valid requested PNG/PDF formats were declared")
        timeout = deadline.remaining() - deadline.final_reserve
        if timeout <= 0:
            raise TimeoutError("No export time remains after finalization reserve")
        returned = export_figure(
            figure_dir / "figure.svg", figure_dir,
            dpi=spec["canvas"]["dpi"], formats=requested_exports, timeout=timeout,
        )
        export_report = _read_export_report(figure_dir, returned)
    recorder.run("export", export_primary, deadline=deadline)
    if export_report:
        recorder.run(
            "export_validation",
            lambda: _audit_exports(spec, figure_dir, export_report, requested_exports, audit),
            deadline=deadline,
        )
    elif svg_exists:
        audit.error("export_report_missing", "No readable export_report.json or returned export report is available.", stage="export_validation")

    reproducibility: Dict[str, Any] = {"method": "render.build_figure called a second time; only SVG bytes compared; exports not repeated", "second_render_attempted": False}

    def reproduce_svg() -> None:
        if not svg_exists:
            raise ValueError("Reproducibility check skipped because primary SVG is absent")
        if deadline.remaining() <= deadline.final_reserve:
            raise TimeoutError("Insufficient time remains for second SVG rendering and finalization")
        repro_work = work_dir / "repro"
        repro_svg = repro_work / "figure" / "figure.svg"
        _remove_stale_outputs(repro_work / "figure", ("figure.svg",))
        second = build_figure(spec, str(input_dir), str(repro_work))
        reproducibility["second_render_attempted"] = True
        if not isinstance(second, Mapping) or not repro_svg.is_file():
            raise ValueError("Second renderer did not create work/repro/figure/figure.svg")
        first_hash, second_hash = sha256_file(figure_dir / "figure.svg"), sha256_file(repro_svg)
        reproducibility.update({"primary_svg_sha256": first_hash, "second_svg_sha256": second_hash, "byte_identical": first_hash == second_hash})
        if first_hash != second_hash:
            audit.error("reproducibility_svg_mismatch", "Second SVG byte SHA256 differs from primary SVG.", stage="reproducibility")
    recorder.run("reproducibility", reproduce_svg, deadline=deadline)

    # Copy all available products before final status assembly: partial cases keep
    # their real artifacts, and missing required exports remain visibly missing.
    _copy_deliverables(spec_path, figure_dir, output_dir)
    result = _base_full_result(case, "partial", "Case processing completed with findings.")
    result["sources"] = _source_records(inventory, spec, input_dir) if spec else []
    result["evidence"] = _evidence_records(spec)
    declared_uncertainties = spec.get("uncertainties", []) if isinstance(spec.get("uncertainties", []), list) else []
    if declared_uncertainties:
        audit.warning(
            "declared_scientific_uncertainty",
            "The Agent declared {} scientific uncertainty/uncertainties; status cannot be success.".format(len(declared_uncertainties)),
            stage="result_assembly", scientific=True,
        )
    science_warnings = [item["message"] for item in audit.warnings if item.get("scientific_or_unit")]
    result["uncertainties"] = _dedupe(list(declared_uncertainties) + science_warnings)
    if not isinstance(spec.get("uncertainties", []), list) and spec:
        audit.error("spec_uncertainties_schema", "spec.uncertainties must be an array when supplied.", stage="result_assembly")
    result["human_confirm"] = copy.deepcopy(spec.get("human_confirm", [])) if isinstance(spec.get("human_confirm", []), list) else []
    if result["human_confirm"]:
        audit.force_partial = True
        audit.warning(
            "human_confirmation_pending",
            "The spec contains {} unresolved human confirmation item(s); status cannot be success.".format(len(result["human_confirm"])),
            stage="result_assembly", scientific=True,
        )
    if spec and not isinstance(spec.get("human_confirm", []), list):
        audit.error("spec_human_confirm_schema", "spec.human_confirm must be an array when supplied.", stage="result_assembly")
    try:
        changes = read_json(figure_dir / "change_records.json")
        result["change_records"] = changes if isinstance(changes, list) else []
        if not isinstance(changes, list):
            raise ValueError("change_records.json root must be an array")
    except Exception as exc:
        result["change_records"] = []
        if svg_exists:
            audit.error("change_records_unreadable", _error_text(exc), stage="result_assembly")
    result["export_report"] = export_report
    result["reproducibility"] = reproducibility
    limitations = []
    if isinstance(spec.get("limitations"), list):
        limitations.extend(spec["limitations"])
    if isinstance(export_report.get("limitations"), list):
        limitations.extend(export_report["limitations"])
    for warning in audit.warnings:
        if warning["code"] in ("png_dpi_metadata_unavailable", "png_blank_check_unavailable", "pdf_page_count_unavailable", "svg_font_declaration_unobserved"):
            limitations.append(warning["message"])
    if raster_base:
        limitations.append("原始位图像素仅被保留，未矢量化；只有新增叠加层可编辑，raster_base_editable=false，不得声称全矢量。")
    result["limitations"] = _dedupe(limitations)
    result["capabilities"] = {
        "svg_structured_source": (output_dir / "figure.svg").is_file(),
        "raster_base_editable": False if raster_base else None,
        "overlay_elements_editable": True if raster_base else None,
        "fully_vector": False if raster_base else bool(spec.get("mode") == "abstract" and (output_dir / "figure.svg").is_file()),
        "actual_export_formats_verified": sorted(
            fmt for fmt, item in audit.details.get("exports", {}).items()
            if isinstance(item, Mapping) and item.get("success") is True
        ),
        "evidence_quote_locator_audit": audit.details.get("evidence", {}),
        "scientific_semantics_review": "Agent/native scientific review required; machine quote matching is not semantic proof.",
        "chart_resolution_recomputed": bool(audit.details.get("charts")),
        "byte_reproducibility_checked": bool(reproducibility.get("second_render_attempted")),
    }
    if result["capabilities"]["fully_vector"] is True:
        svg_detail = audit.details.get("svg", {})
        if svg_detail.get("image_count"):
            result["capabilities"]["fully_vector"] = False
    result["exceptions"] = audit.exception_strings()
    result["checks"] = audit.as_dict()
    write_json(output_dir / "checks.json", result["checks"])

    _map_contract(case, spec, result, output_dir, requested_exports, export_report, raster_base, audit)
    # Refresh after unknown/empty-contract errors so the result exposes the full audit.
    result["exceptions"] = audit.exception_strings()
    has_svg = (output_dir / "figure.svg").is_file()
    required_exports_ok = bool(requested_exports) and all(
        isinstance(export_report.get("formats", {}).get(fmt), Mapping)
        and export_report["formats"][fmt].get("success") is True
        and (figure_dir / ("figure." + fmt)).is_file()
        for fmt in requested_exports
    ) if isinstance(export_report.get("formats"), Mapping) else False
    truncated = bool(audit.details.get("svg", {}).get("truncated"))
    unknown_contract = any(error["code"] in ("unknown_output_contract_field", "required_contract_field_empty") for error in audit.errors)
    if not has_svg:
        status = "failed"
        reason = "No deliverable figure.svg was produced; earlier real artifacts and all stage errors are retained."
    elif audit.errors or truncated or not required_exports_ok or unknown_contract or audit.force_partial:
        status = "partial"
        reason = "Figure artifacts were retained, but errors/truncation/export, contract, or scientific/unit findings prevent success."
    else:
        status = "success"
        reason = "Independent checks, requested exports, required non-empty contract fields, and byte-identical second SVG rendering passed."
    result["status"] = status
    result["status_reason"] = reason
    result["exceptions"] = audit.exception_strings()
    result["checks"] = audit.as_dict(status)
    write_json(output_dir / "checks.json", result["checks"])

    # All hashes are deliberately computed only after final checks and copies.
    result["artifacts"] = _deliverable_records(output_dir)
    run_record = {
        "schema_version": "source-bound-ga-run-record/1.0",
        "case_id": case_identifier(case),
        "started_at": started_wall,
        "finished_at": _utc_now(),
        "timeout_seconds": deadline.seconds,
        "elapsed_seconds_at_record": round(time.monotonic() - deadline.started, 6),
        "export_reserve_seconds": deadline.export_reserve,
        "finalization_reserve_seconds": deadline.final_reserve,
        "stages": recorder.stages,
        "errors": audit.errors,
        "benchmark_scores": None,
        "benchmark_note": "No benchmark was run and no score is claimed.",
        "status": status,
    }
    write_json(output_dir / "run_record.json", run_record)
    result["artifacts"] = _deliverable_records(output_dir)
    # Refresh file descriptors after checks.json/run_record.json final writes.
    _map_contract(case, spec, result, output_dir, requested_exports, export_report, raster_base, audit, refresh_only=True)
    result["status"] = status
    result["status_reason"] = reason
    result["checks"] = audit.as_dict(status)
    result["exceptions"] = audit.exception_strings()
    # result.md is generated before the last artifact pass and never included in
    # result.json itself, avoiding an impossible self-referential result hash.
    write_text(output_dir / "result.md", _markdown_summary(result, output_dir))
    result["artifacts"] = _deliverable_records(output_dir)
    # A final live verification catches stale snapshots; if anything changed,
    # replace records once and verify again rather than trusting earlier hashes.
    fresh = _deliverable_records(output_dir)
    if canonical_json(fresh) != canonical_json(result["artifacts"]):
        result["artifacts"] = fresh
    write_json(output_dir / "result.json", result)
    verified = {item["path"]: item["sha256"] for item in _deliverable_records(output_dir)}
    recorded = {item["path"]: item["sha256"] for item in result["artifacts"]}
    if verified != recorded:
        # This should be unreachable for local regular files; write the honest
        # freshest snapshot rather than keeping known-stale hashes.
        result["artifacts"] = _deliverable_records(output_dir)
        write_json(output_dir / "result.json", result)
        verified = {item["path"]: item["sha256"] for item in _deliverable_records(output_dir)}
        recorded = {item["path"]: item["sha256"] for item in result["artifacts"]}
        if verified != recorded:
            sys.stderr.write("Artifact hash verification remained unstable; files changed during finalization.\n")
            return 2 if status != "failed" else 1
    if status == "success":
        return 0
    if status == "partial":
        return 2
    return 1


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        return run_case(args)
    except Exception as exc:
        message = _error_text(exc)
        # Best effort emergency result: retain any existing durable startup stub
        # and add only real failure information, without claiming later stages.
        try:
            output = Path(args.output).expanduser()
            output.mkdir(parents=True, exist_ok=True)
            result_path = output / "result.json"
            try:
                result = read_json(result_path)
                if not isinstance(result, dict):
                    raise ValueError("existing result is not an object")
            except Exception:
                try:
                    case = read_json(Path(args.case).expanduser())
                    if not isinstance(case, dict):
                        case = {}
                except Exception:
                    case = {}
                result = _base_full_result(case, "failed", "Orchestration failed before complete result assembly.")
            result["status"] = "failed"
            result["status_reason"] = message
            exceptions = result.get("exceptions", []) if isinstance(result.get("exceptions"), list) else []
            exceptions.append("unhandled_orchestration_error: " + message)
            result["exceptions"] = exceptions
            result.setdefault("capabilities", {})
            result.setdefault("limitations", [])
            result.setdefault("reproducibility", {})
            result.setdefault("human_confirm", [])
            result.setdefault("export_report", {})
            result.setdefault("checks", {})
            write_json(result_path, result)
            write_json(output / "run_record.json", {
                "schema_version": "source-bound-ga-run-record/1.0",
                "case_id": result.get("case_id", "unknown_case"),
                "finished_at": _utc_now(),
                "status": "failed",
                "stages": [],
                "errors": [{"code": "unhandled_orchestration_error", "message": message}],
                "benchmark_scores": None,
            })
        except Exception as secondary:
            sys.stderr.write("Could not write emergency result: {}\n".format(_error_text(secondary)))
        sys.stderr.write("run_case.py failed: {}\n".format(message))
        return 1


if __name__ == "__main__":
    sys.exit(main())
