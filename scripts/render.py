#!/usr/bin/env python3
"""Deterministic, source-bound SVG renderer for graphical abstracts.

This module performs mechanical layout and editing only.  Scientific planning,
claim selection, and evidence interpretation belong to the Agent-authored spec.
It uses only the standard library, with optional Pillow for raster dimensions.
SVG is the sole rendering output; PNG/PDF conversion belongs to export_svg.py.
"""
from __future__ import annotations

import argparse
import base64
import copy
import hashlib
import json
import math
import mimetypes
from pathlib import Path
import re
import struct
import sys
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from common import (
    canonical_json,
    read_json,
    relative_input_path,
    safe_id,
    sha256_bytes,
    sha256_file,
    write_json,
    write_text,
)
from data import resolution_digest, resolve_chart

__all__ = ["build_figure", "main"]

SVG = "http://www.w3.org/2000/svg"
XLINK = "http://www.w3.org/1999/xlink"
INKSCAPE = "http://www.inkscape.org/namespaces/inkscape"
ET.register_namespace("", SVG)
ET.register_namespace("xlink", XLINK)
ET.register_namespace("inkscape", INKSCAPE)

ROLES = ("problem", "method", "result", "conclusion")
RELATIONS = ("activates", "inhibits", "binds", "transport", "undirected")
PALETTE = ("#0072B2", "#E69F00", "#009E73", "#D55E00", "#CC79A7", "#56B4E9", "#F0E442")
INK = "#222222"
MUTED = "#666666"
RELATION_COLOURS = {
    "activates": "#0072B2",
    "inhibits": "#D55E00",
    "binds": "#CC79A7",
    "transport": "#009E73",
    "undirected": "#666666",
}
ROLE_LABELS = {"problem": "PROBLEM", "method": "METHOD", "result": "RESULT", "conclusion": "CONCLUSION"}


def _tag(name: str) -> str:
    return "{%s}%s" % (SVG, name)


def _local(name: Any) -> str:
    if not isinstance(name, str):
        return ""
    return name.rsplit("}", 1)[-1]


def _fmt(value: Any) -> str:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("SVG geometry must be finite")
    if abs(number) < 0.0000000005:
        number = 0.0
    text = format(number, ".10f").rstrip("0").rstrip(".")
    return text if text not in ("", "-0") else "0"


def _number(value: Any, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("%s must be a finite number" % where)
    value = float(value)
    if not math.isfinite(value):
        raise ValueError("%s must be a finite number" % where)
    return value


def _string(value: Any, where: str, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise ValueError("%s must be a %sstring" % (where, "non-empty " if not allow_empty else ""))
    return value


def _el(parent: ET.Element, name: str, attrs: Optional[Mapping[str, Any]] = None, text: Optional[str] = None) -> ET.Element:
    element = ET.SubElement(parent, _tag(name))
    for key, value in (attrs or {}).items():
        if value is not None:
            element.set(str(key), _fmt(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else str(value))
    if text is not None:
        element.text = text
    return element


def _layer(parent: ET.Element, identifier: str, label: str) -> ET.Element:
    return _el(parent, "g", {
        "id": identifier,
        "{%s}groupmode" % INKSCAPE: "layer",
        "{%s}label" % INKSCAPE: label,
    })


def _style_set(element: ET.Element, prop: str, value: str) -> None:
    """Inline !important declarations outrank presentation attributes/CSS rules."""
    declarations: List[Tuple[str, str]] = []
    for part in (element.get("style") or "").split(";"):
        if not part.strip() or ":" not in part:
            if part.strip():
                declarations.append(("", part.strip()))
            continue
        key, old = part.split(":", 1)
        if key.strip().casefold() != prop.casefold():
            declarations.append((key.strip(), old.strip()))
    declarations.append((prop, value + " !important"))
    rendered = []
    for key, old in declarations:
        rendered.append((key + ":" + old) if key else old)
    element.set("style", ";".join(rendered))


def _style_get(element: ET.Element, prop: str) -> Optional[str]:
    found = None
    for part in (element.get("style") or "").split(";"):
        if ":" in part:
            key, value = part.split(":", 1)
            if key.strip().casefold() == prop.casefold():
                found = value.strip()
    return found


def _char_em(char: str) -> float:
    if char == "\t":
        return 1.32
    if char.isspace():
        return 0.33
    code = ord(char)
    if (
        0x1100 <= code <= 0x115F or 0x2E80 <= code <= 0xA4CF
        or 0xAC00 <= code <= 0xD7A3 or 0xF900 <= code <= 0xFAFF
        or 0xFE10 <= code <= 0xFE6F or 0xFF00 <= code <= 0xFF60
        or 0xFFE0 <= code <= 0xFFE6 or 0x20000 <= code <= 0x3FFFD
    ):
        return 1.0
    if char in "ilI.,:;!|'’":
        return 0.28
    if char in "mwMW@%":
        return 0.86
    if char.isupper():
        return 0.64
    if char.isdigit():
        return 0.56
    return 0.53


def _width(text: str, size: float) -> float:
    return sum(_char_em(char) for char in text) * size


def _tokens(text: str) -> List[str]:
    # Deterministic typography only: Latin/number words stay together, CJK and
    # punctuation can break per character.  No scientific interpretation occurs.
    return re.findall(r"\n|[A-Za-z0-9]+(?:[.'/%+\-][A-Za-z0-9]+)*|[ \t]+|.", text, flags=re.DOTALL)


def _break_token(token: str, max_width: float, size: float) -> List[str]:
    pieces: List[str] = []
    current = ""
    for char in token:
        candidate = current + char
        if current and _width(candidate, size) > max_width:
            pieces.append(current)
            current = char
        else:
            current = candidate
    if current:
        pieces.append(current)
    return pieces or [""]


def _wrap_paragraph(text: str, max_width: float, size: float) -> List[str]:
    lines: List[str] = []
    current = ""
    for raw_token in _tokens(text):
        for token in ([""] if raw_token == "" else [raw_token]):
            if token == "\n":
                lines.append(current.rstrip())
                current = ""
                continue
            if token.isspace():
                token = " "
                if not current:
                    continue
            candidates = [token]
            if _width(token, size) > max_width:
                candidates = _break_token(token, max_width, size)
            for candidate in candidates:
                joined = current + candidate
                if current and _width(joined, size) > max_width + 0.000001:
                    lines.append(current.rstrip())
                    current = candidate.lstrip() if candidate.isspace() else candidate
                else:
                    current = joined
    lines.append(current.rstrip())
    return lines or [""]


def _wrap(text: str, max_width: float, size: float) -> List[str]:
    if max_width <= 0:
        return [text]
    lines: List[str] = []
    paragraphs = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    for index, paragraph in enumerate(paragraphs):
        lines.extend(_wrap_paragraph(paragraph, max_width, size))
        if index + 1 < len(paragraphs) and paragraphs[index] == "":
            # The paragraph itself already supplies the line break.
            pass
    return lines or [""]


def _ellipsize(line: str, remainder: str, max_width: float, size: float) -> str:
    combined = (line + remainder).strip()
    if not combined:
        return ""
    result = line.rstrip()
    while result and _width(result + "…", size) > max_width:
        result = result[:-1].rstrip()
    if not result:
        result = combined
        while result and _width(result[:-1] + "…", size) > max_width:
            result = result[:-1]
        return (result[:-1] + "…") if result else "…"
    return result + "…"


class _RenderState:
    def __init__(self) -> None:
        self.warnings: List[str] = []
        self.truncated: List[Dict[str, Any]] = []
        self.content: List[Dict[str, Any]] = []
        self.ids: set = set()

    def warn(self, message: str) -> None:
        if message not in self.warnings:
            self.warnings.append(message)

    def new_id(self, identifier: str) -> str:
        if identifier in self.ids:
            raise ValueError("Duplicate rendered SVG id: %s" % identifier)
        self.ids.add(identifier)
        return identifier


def _text_block(
    parent: ET.Element,
    state: _RenderState,
    identifier: str,
    text: str,
    x: float,
    y: float,
    width: float,
    height: float,
    font_size: float,
    font_family: str,
    *,
    min_size: float = 14.0,
    fill: str = INK,
    weight: str = "normal",
    anchor: str = "start",
    line_height: float = 1.22,
    transform: Optional[str] = None,
) -> ET.Element:
    """Wrap, shrink to an honest minimum, then ellipsize with an audit trail."""
    text = _string(text, identifier + " text", allow_empty=True)
    min_size = min(min_size, font_size)
    chosen = font_size
    lines: List[str] = []
    max_lines = 1
    steps = max(0, int(round((font_size - min_size) * 2)))
    for step in range(steps + 1):
        candidate_size = max(min_size, font_size - step * 0.5)
        candidate_lines = _wrap(text, width, candidate_size)
        candidate_max = max(1, int(math.floor((height + candidate_size * 0.12) / (candidate_size * line_height))))
        if len(candidate_lines) <= candidate_max and all(_width(line, candidate_size) <= width + 0.01 for line in candidate_lines):
            chosen = candidate_size
            lines = candidate_lines
            max_lines = candidate_max
            break
        chosen = candidate_size
        lines = candidate_lines
        max_lines = candidate_max
    has_extra_lines = len(lines) > max_lines
    has_wide_line = any(_width(line, chosen) > width + 0.01 for line in lines)
    truncated = has_extra_lines or has_wide_line
    if truncated:
        kept = lines[:max_lines]
        if kept and has_extra_lines:
            remainder = "".join(lines[max_lines:])
            kept[-1] = _ellipsize(kept[-1], remainder, width, chosen)
        # An indivisible glyph/Latin token can be wider than the whole box.
        # Record and ellipsize it too, rather than silently letting it overflow.
        kept = [_ellipsize(line, "", width, chosen) if _width(line, chosen) > width + 0.01 else line
                for line in kept]
        lines = kept or ["…"]
    displayed = "\n".join(lines)
    attrs: Dict[str, Any] = {
        "id": state.new_id(identifier), "x": x, "y": y + chosen,
        "font-family": font_family, "font-size": chosen, "font-weight": weight,
        "fill": fill, "text-anchor": anchor,
    }
    if transform:
        attrs["transform"] = transform
    if truncated:
        attrs["data-full-text"] = text
    element = _el(parent, "text", attrs)
    for index, line in enumerate(lines):
        tspan = _el(element, "tspan", {
            "x": x,
            "y": y + chosen + index * chosen * line_height,
        }, line)
        if line.startswith(" ") or line.endswith(" "):
            tspan.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
    if truncated:
        record = {
            "element_id": identifier,
            "reason": "Text did not fit after deterministic wrapping and font reduction to %.1f px." % chosen,
            "full_text": text,
            "displayed_text": displayed,
            "font_size": chosen,
            "box": {"x": x, "y": y, "width": width, "height": height},
        }
        state.truncated.append(record)
        state.warn("Truncated element %s; full text is retained in data-full-text." % identifier)
    return element


def _validate_evidence(spec: Mapping[str, Any]) -> Dict[str, Dict[str, str]]:
    evidence = spec.get("evidence", {})
    if not isinstance(evidence, dict):
        raise ValueError("evidence must be an object keyed by eid")
    output: Dict[str, Dict[str, str]] = {}
    for eid, item in evidence.items():
        _string(eid, "evidence eid")
        if not isinstance(item, dict):
            raise ValueError("evidence.%s must be an object" % eid)
        output[str(eid)] = {
            "source_file": _string(item.get("source_file"), "evidence.%s.source_file" % eid),
            "locator": _string(item.get("locator"), "evidence.%s.locator" % eid),
            "quote": _string(item.get("quote"), "evidence.%s.quote" % eid),
        }
    return output


def _eid(value: Any, evidence: Mapping[str, Any], where: str, required: bool = True) -> str:
    if value is None and not required:
        return ""
    result = _string(value, where + ".eid")
    if result not in evidence:
        raise ValueError("%s references unknown evidence eid %r" % (where, result))
    return result


def _source_entry(eid: str, evidence: Mapping[str, Any]) -> Dict[str, Any]:
    if not eid:
        return {"eid": "", "source_file": "", "locator": "", "quote": ""}
    item = evidence[eid]
    return {"eid": eid, "source_file": item["source_file"], "locator": item["locator"], "quote": item["quote"]}


def _canvas(spec: Mapping[str, Any]) -> Dict[str, Any]:
    value = spec.get("canvas", {})
    if not isinstance(value, dict):
        raise ValueError("canvas must be an object")
    width = _number(value.get("width", 1600), "canvas.width")
    height = _number(value.get("height", 900), "canvas.height")
    dpi = _number(value.get("dpi", 300), "canvas.dpi")
    if not (640 <= width <= 5000 and 400 <= height <= 3000):
        raise ValueError("canvas width/height must be within 640..5000 and 400..3000 CSS px")
    if not 72 <= dpi <= 1200:
        raise ValueError("canvas.dpi must be within 72..1200")
    estimated_export_pixels = width * height * (dpi / 96.0) ** 2
    if estimated_export_pixels > 100_000_000:
        raise ValueError("requested canvas and dpi exceed the 100-megapixel export safety limit")
    exports = value.get("exports", ["png", "pdf"])
    if not isinstance(exports, list) or not exports or any(item not in ("png", "pdf") for item in exports):
        raise ValueError("canvas.exports must be a non-empty list containing only png/pdf")
    return {
        "width": int(width) if width.is_integer() else width,
        "height": int(height) if height.is_integer() else height,
        "dpi": int(dpi) if dpi.is_integer() else dpi,
        "background": _string(value.get("background", "#FFFFFF"), "canvas.background"),
        "font_family": _string(value.get("font_family", "Arial, sans-serif"), "canvas.font_family"),
        "exports": list(exports),
    }


def _validate_panel(panel: Any, index: int, evidence: Mapping[str, Any]) -> None:
    where = "panels[%d]" % index
    if not isinstance(panel, dict):
        raise ValueError(where + " must be an object")
    _string(panel.get("id"), where + ".id")
    if panel.get("role") not in ROLES:
        raise ValueError(where + ".role must be problem/method/result/conclusion")
    kind = panel.get("kind")
    if kind not in ("mechanism", "flow", "chart", "text"):
        raise ValueError(where + ".kind must be mechanism/flow/chart/text")
    _string(panel.get("title"), where + ".title", allow_empty=True)
    if kind in ("mechanism", "flow"):
        nodes, edges = panel.get("nodes"), panel.get("edges", [])
        if not isinstance(nodes, list) or not nodes or not isinstance(edges, list):
            raise ValueError(where + " requires non-empty nodes and an edges array")
        node_ids = set()
        for node_index, node in enumerate(nodes):
            nw = "%s.nodes[%d]" % (where, node_index)
            if not isinstance(node, dict):
                raise ValueError(nw + " must be an object")
            nid = _string(node.get("id"), nw + ".id")
            if nid in node_ids:
                raise ValueError("Duplicate node id %s in %s" % (nid, where))
            node_ids.add(nid)
            _string(node.get("label"), nw + ".label")
            if node.get("kind") not in ("molecule", "process", "sample", "cell", "organelle"):
                raise ValueError(nw + ".kind is unsupported")
            _eid(node.get("eid"), evidence, nw)
            if "rank" in node:
                _number(node["rank"], nw + ".rank")
            if "lane" in node:
                _string(str(node["lane"]), nw + ".lane", allow_empty=True)
            if "compartment" in node:
                _string(node["compartment"], nw + ".compartment")
        edge_ids = set()
        for edge_index, edge in enumerate(edges):
            ew = "%s.edges[%d]" % (where, edge_index)
            if not isinstance(edge, dict):
                raise ValueError(ew + " must be an object")
            eid_value = _string(edge.get("id"), ew + ".id")
            if eid_value in edge_ids:
                raise ValueError("Duplicate edge id %s in %s" % (eid_value, where))
            edge_ids.add(eid_value)
            if edge.get("source") not in node_ids or edge.get("target") not in node_ids:
                raise ValueError(ew + " source/target must reference declared nodes")
            if edge.get("relation") not in RELATIONS:
                raise ValueError(ew + ".relation is unsupported")
            _eid(edge.get("eid"), evidence, ew)
            if "label" in edge:
                _string(edge["label"], ew + ".label", allow_empty=True)
            if "putative" in edge and not isinstance(edge["putative"], bool):
                raise ValueError(ew + ".putative must be boolean")
        if "scale_bar" in panel:
            scale = panel["scale_bar"]
            if not isinstance(scale, dict):
                raise ValueError(where + ".scale_bar must be an object")
            _string(scale.get("label"), where + ".scale_bar.label")
            _eid(scale.get("eid"), evidence, where + ".scale_bar")
    elif kind == "chart":
        chart = panel.get("chart")
        if not isinstance(chart, dict) or chart.get("type") not in ("bar", "line"):
            raise ValueError(where + ".chart.type must be bar or line")
        if not isinstance(chart.get("data"), dict):
            raise ValueError(where + ".chart.data must follow data.py conventions")
        for key in ("x_label", "y_label", "unit", "series_name"):
            if key in chart:
                _string(chart[key], where + ".chart." + key, allow_empty=(key == "unit"))
        if "show_values" in chart and not isinstance(chart["show_values"], bool):
            raise ValueError(where + ".chart.show_values must be boolean")
    else:
        items = panel.get("items")
        if not isinstance(items, list) or not items:
            raise ValueError(where + " requires a non-empty items array")
        for item_index, item in enumerate(items):
            iw = "%s.items[%d]" % (where, item_index)
            if not isinstance(item, dict):
                raise ValueError(iw + " must be an object")
            _string(item.get("text"), iw + ".text")
            _eid(item.get("eid"), evidence, iw)


def _validate_abstract(spec: Mapping[str, Any], evidence: Mapping[str, Any]) -> Tuple[Dict[str, Any], str]:
    canvas = _canvas(spec)
    layout = spec.get("layout", "hero")
    if layout not in ("hero", "balanced", "data_focus"):
        raise ValueError("layout must be hero/balanced/data_focus")
    title = spec.get("title")
    if title is not None:
        if not isinstance(title, dict):
            raise ValueError("title must be {text,eid}")
        _string(title.get("text"), "title.text")
        _eid(title.get("eid"), evidence, "title")
    narrative = spec.get("narrative", {})
    if not isinstance(narrative, dict):
        raise ValueError("narrative must be an object")
    for role, item in narrative.items():
        if role not in ROLES or not isinstance(item, dict):
            raise ValueError("narrative keys must be problem/method/result/conclusion objects")
        if item.get("status") == "not_in_material":
            _string(item.get("reason"), "narrative.%s.reason" % role)
        else:
            _string(item.get("text"), "narrative.%s.text" % role)
            _eid(item.get("eid"), evidence, "narrative.%s" % role)
    panels = spec.get("panels")
    if not isinstance(panels, list):
        raise ValueError("panels must be an array")
    seen = set()
    for index, panel in enumerate(panels):
        _validate_panel(panel, index, evidence)
        if panel["id"] in seen:
            raise ValueError("Duplicate panel id: %s" % panel["id"])
        seen.add(panel["id"])
    return canvas, layout


def _role_rectangles(layout: str, has_title: bool, canvas_width: float = 1600, canvas_height: float = 900) -> Dict[str, Dict[str, float]]:
    """Compute all panel geometry from the declared canvas, never from a hidden output size."""
    sx, sy = canvas_width / 1600.0, canvas_height / 900.0
    left, gap = 36.0 * sx, 18.0 * min(sx, sy)
    right = canvas_width - left
    top = (96.0 if has_title else 34.0) * sy
    bottom = canvas_height - 36.0 * sy
    width = right - left
    if layout == "balanced":
        cell_w, cell_h = (width - gap) / 2.0, (bottom - top - gap) / 2.0
        return {
            "problem": {"x": left, "y": top, "w": cell_w, "h": cell_h},
            "method": {"x": left + cell_w + gap, "y": top, "w": cell_w, "h": cell_h},
            "result": {"x": left, "y": top + cell_h + gap, "w": cell_w, "h": cell_h},
            "conclusion": {"x": left + cell_w + gap, "y": top + cell_h + gap, "w": cell_w, "h": cell_h},
        }
    band_h = max(96.0, 126.0 * sy)
    main_y = top + band_h + gap
    conclusion_y = bottom - band_h
    main_h = conclusion_y - main_y - gap
    if main_h < 160:
        raise ValueError("canvas height is insufficient for the requested hero layout")
    fraction = 0.34 if layout == "data_focus" else 0.50
    return {
        "problem": {"x": left, "y": top, "w": width, "h": band_h},
        "method": {"x": left, "y": main_y, "w": width * fraction - gap / 2, "h": main_h},
        "result": {"x": left + width * fraction + gap / 2, "y": main_y, "w": width * (1 - fraction) - gap / 2, "h": main_h},
        "conclusion": {"x": left, "y": conclusion_y, "w": width, "h": band_h},
    }


def _panel_id(pid: str) -> str:
    return "panel-" + safe_id(pid)


def _node_id(pid: str, nid: str) -> str:
    return "node-%s-%s" % (safe_id(pid), safe_id(nid))


def _edge_id(pid: str, eid: str) -> str:
    return "edge-%s-%s" % (safe_id(pid), safe_id(eid))


def _chart_resolution(panel: Mapping[str, Any], input_dir: str) -> Dict[str, Any]:
    chart = panel["chart"]
    request = copy.deepcopy(chart)
    request["data"] = copy.deepcopy(chart["data"])
    data = request["data"]
    for key in ("x_label", "y_label", "unit", "series_name"):
        if key in chart:
            data[key] = chart[key]
    resolved = resolve_chart(request, input_dir)
    # Absolute host paths do not enter a portable resolved artifact or digest.
    resolved["source_file"] = _string(data.get("file"), "chart.data.file")
    resolved["panel_id"] = panel["id"]
    resolved["chart_type"] = chart["type"]
    digest = resolution_digest(resolved)
    return {"digest": digest, "resolution": resolved}


def _defs(root: ET.Element) -> ET.Element:
    for child in root:
        if _local(child.tag) == "defs":
            return child
    defs = ET.Element(_tag("defs"))
    root.insert(0, defs)
    return defs


def _marker(defs: ET.Element, identifier: str, colour: str, inhibition: bool = False) -> None:
    marker = _el(defs, "marker", {
        "id": identifier, "viewBox": "0 0 10 10", "refX": 9, "refY": 5,
        "markerWidth": 7, "markerHeight": 7, "orient": "auto-start-reverse", "markerUnits": "strokeWidth",
    })
    if inhibition:
        _el(marker, "path", {"d": "M 8 0 L 8 10", "fill": "none", "stroke": colour, "stroke-width": 1.8})
    else:
        _el(marker, "path", {"d": "M 0 0 L 10 5 L 0 10 z", "fill": colour, "stroke": "none"})


def _reading_connectors(parent: ET.Element, rects: Mapping[str, Mapping[str, float]], layout: str) -> None:
    def center(rect: Mapping[str, float]) -> Tuple[float, float]:
        return rect["x"] + rect["w"] / 2, rect["y"] + rect["h"] / 2
    pairs = [("problem", "method"), ("method", "result"), ("result", "conclusion")]
    for index, (source_role, target_role) in enumerate(pairs):
        a, b = rects[source_role], rects[target_role]
        ax, ay = center(a)
        bx, by = center(b)
        if layout == "balanced":
            if abs(a["y"] - b["y"]) < 1:
                start, end = (a["x"] + a["w"], ay), (b["x"], by)
            else:
                start, end = (ax, a["y"] + a["h"]), (bx, b["y"])
        elif source_role == "problem":
            start, end = (ax, a["y"] + a["h"]), (ax, b["y"])
        elif source_role == "method":
            start, end = (a["x"] + a["w"], ay), (b["x"], by)
        else:
            start, end = (ax, a["y"] + a["h"]), (ax, b["y"])
        group = _el(parent, "g", {"id": "reading-order-%d" % (index + 1), "data-semantics": "reading-order-only"})
        _el(group, "line", {"x1": start[0], "y1": start[1], "x2": end[0], "y2": end[1],
                            "stroke": "#999999", "stroke-width": 1.8})
        dx, dy = end[0] - start[0], end[1] - start[1]
        length = math.hypot(dx, dy)
        if length:
            ux, uy = dx / length, dy / length
            base_x, base_y = end[0] - ux * 9, end[1] - uy * 9
            px, py = -uy * 4.5, ux * 4.5
            points = [(end[0], end[1]), (base_x + px, base_y + py), (base_x - px, base_y - py)]
            _el(group, "polygon", {"points": " ".join("%s,%s" % (_fmt(x), _fmt(y)) for x, y in points),
                                    "fill": "#999999", "stroke": "none"})


def _rank_nodes(nodes: Sequence[Mapping[str, Any]], edges: Sequence[Mapping[str, Any]]) -> List[float]:
    explicit = all("rank" in node for node in nodes)
    if explicit:
        return [float(node["rank"]) for node in nodes]
    index = {node["id"]: i for i, node in enumerate(nodes)}
    outgoing: Dict[str, List[str]] = {node["id"]: [] for node in nodes}
    indegree = {node["id"]: 0 for node in nodes}
    for edge in edges:
        source, target = edge["source"], edge["target"]
        if source != target:
            outgoing[source].append(target)
            indegree[target] += 1
    # Topological layout is an positioning device only; relation rendering below
    # retains binding/undirected semantics and never upgrades them to causality.
    ranks = [0.0] * len(nodes)
    ready = [node["id"] for node in nodes if indegree[node["id"]] == 0]
    visited = set()
    while ready:
        ready.sort(key=index.__getitem__)
        current = ready.pop(0)
        if current in visited:
            continue
        visited.add(current)
        for target in outgoing[current]:
            ranks[index[target]] = max(ranks[index[target]], ranks[index[current]] + 1)
            indegree[target] -= 1
            if indegree[target] == 0:
                ready.append(target)
    cyclic = [node["id"] for node in nodes if node["id"] not in visited]
    for node_id in cyclic:
        ranks[index[node_id]] = (max(ranks) + 1) if ranks else 0
    for i, node in enumerate(nodes):
        if "rank" in node:
            ranks[i] = float(node["rank"])
    return ranks


def _boundary(cx: float, cy: float, tx: float, ty: float, w: float, h: float, elliptical: bool) -> Tuple[float, float]:
    dx, dy = tx - cx, ty - cy
    if abs(dx) + abs(dy) < 1e-9:
        return cx, cy
    if elliptical:
        factor = 1.0 / math.sqrt((dx * dx) / ((w / 2) ** 2) + (dy * dy) / ((h / 2) ** 2))
    else:
        factor = min((w / 2) / max(abs(dx), 1e-9), (h / 2) / max(abs(dy), 1e-9))
    return cx + dx * factor, cy + dy * factor


def _edge_line(parent: ET.Element, relation: str, start: Tuple[float, float], end: Tuple[float, float], putative: bool, marker_prefix: str = "ga") -> ET.Element:
    """Draw relation semantics explicitly so every exporter preserves them.

    MuPDF does not consistently render SVG markers/dashes.  Explicit segments,
    arrow polygons and inhibition bars make PNG/PDF agree with the editable SVG
    rather than merely recording a marker attribute that a backend may ignore.
    """
    colour = RELATION_COLOURS[relation]
    group = _el(parent, "g", {"data-relation": relation, "data-putative": str(bool(putative)).lower()})
    dx, dy = end[0] - start[0], end[1] - start[1]
    length = math.hypot(dx, dy)
    ux, uy = (dx / length, dy / length) if length else (1.0, 0.0)
    if putative and length:
        distance = 0.0
        while distance < length:
            segment_end = min(length, distance + 7.0)
            _el(group, "line", {
                "x1": start[0] + ux * distance, "y1": start[1] + uy * distance,
                "x2": start[0] + ux * segment_end, "y2": start[1] + uy * segment_end,
                "stroke": colour, "stroke-width": 2.2, "fill": "none", "stroke-dasharray": "7 5",
                "data-explicit-dash": "true",
            })
            distance += 12.0
    else:
        _el(group, "line", {"x1": start[0], "y1": start[1], "x2": end[0], "y2": end[1],
                            "stroke": colour, "stroke-width": 2.2, "fill": "none"})
    if relation in ("activates", "transport"):
        base_x, base_y = end[0] - ux * 12, end[1] - uy * 12
        px, py = -uy * 5.5, ux * 5.5
        points = [(end[0], end[1]), (base_x + px, base_y + py), (base_x - px, base_y - py)]
        _el(group, "polygon", {"points": " ".join("%s,%s" % (_fmt(x), _fmt(y)) for x, y in points),
                                "fill": colour, "stroke": "none", "data-terminal": "arrow"})
    elif relation == "inhibits":
        px, py = -uy * 9.0, ux * 9.0
        _el(group, "line", {"x1": end[0] - px, "y1": end[1] - py, "x2": end[0] + px, "y2": end[1] + py,
                            "stroke": colour, "stroke-width": 3.2, "data-terminal": "inhibition"})
    return group


def _render_mechanism(
    parent: ET.Element, state: _RenderState, panel: Mapping[str, Any], rect: Mapping[str, float],
    content_rect: Mapping[str, float], font_family: str, evidence: Mapping[str, Any],
) -> None:
    pid = panel["id"]
    nodes, edges = panel["nodes"], panel.get("edges", [])
    has_scale = "scale_bar" in panel
    relations = list(dict.fromkeys(edge["relation"] for edge in edges))
    putative = any(edge.get("putative", False) for edge in edges)
    relation_labels = {"activates": "activation", "inhibits": "inhibition", "binds": "binding",
                       "transport": "transport", "undirected": "undirected association"}
    legend_items = []
    for relation in relations:
        label = relation_labels[relation]
        label_w = max(70.0, _width(label, 12) + 5)
        legend_items.append((relation, label, label_w, label_w + 57))
    legend_rows = 0
    row_width = 0.0
    for _, _, _, item_w in legend_items:
        if row_width and row_width + item_w > max(80.0, content_rect["w"] - 24):
            legend_rows += 1
            row_width = 0.0
        row_width += item_w
    if legend_items:
        legend_rows += 1
    legend_h = (26.0 * legend_rows + 8.0) if relations else 0.0
    if putative:
        legend_h += 26.0
    if has_scale:
        legend_h += 30.0
    area = {
        "x": content_rect["x"] + 10, "y": content_rect["y"] + 6,
        "w": max(20.0, content_rect["w"] - 20),
        "h": max(20.0, content_rect["h"] - legend_h - 12),
    }
    ranks = _rank_nodes(nodes, edges)
    rank_values = sorted(set(ranks))
    lanes = list(dict.fromkeys(str(node.get("lane", "")) for node in nodes))
    rank_groups: Dict[float, List[int]] = {rank: [] for rank in rank_values}
    for i, rank in enumerate(ranks):
        rank_groups[rank].append(i)
    for indices in rank_groups.values():
        indices.sort(key=lambda i: (lanes.index(str(nodes[i].get("lane", ""))), i))
    positions: Dict[str, Dict[str, Any]] = {}
    for rank_index, rank in enumerate(rank_values):
        indices = rank_groups[rank]
        cx = area["x"] + area["w"] * (rank_index + 0.5) / len(rank_values)
        node_w = max(36.0, min(166.0, area["w"] / len(rank_values) - 34))
        if area["w"] / len(rank_values) - 20 < 36:
            state.warn("Panel %s is dense horizontally; mechanism nodes may require a more spacious Agent layout." % pid)
        available_node_h = area["h"] / len(indices) - 10
        if available_node_h < 24:
            state.warn("Panel %s is dense vertically; mechanism nodes may overlap and text is explicitly audited for fit." % pid)
        for order, node_index in enumerate(indices):
            node = nodes[node_index]
            cy = area["y"] + area["h"] * (order + 0.5) / len(indices)
            elliptical = node["kind"] in ("cell", "organelle")
            node_h = max(24.0, min(72.0 if elliptical else 60.0, available_node_h))
            positions[node["id"]] = {
                "cx": cx, "cy": cy, "w": node_w, "h": node_h,
                "elliptical": elliptical, "node": node,
            }
    compartments: Dict[str, List[Dict[str, Any]]] = {}
    for info in positions.values():
        compartment = info["node"].get("compartment")
        if compartment:
            compartments.setdefault(compartment, []).append(info)
    for compartment_index, (name, infos) in enumerate(compartments.items()):
        x1 = min(info["cx"] - info["w"] / 2 for info in infos) - 12
        y1 = min(info["cy"] - info["h"] / 2 for info in infos) - 24
        x2 = max(info["cx"] + info["w"] / 2 for info in infos) + 12
        y2 = max(info["cy"] + info["h"] / 2 for info in infos) + 12
        group = _el(parent, "g", {"id": state.new_id("compartment-%s-%s" % (safe_id(pid), safe_id(name)))})
        _el(group, "rect", {
            "x": x1, "y": y1, "width": x2 - x1, "height": y2 - y1, "rx": 14,
            "fill": PALETTE[compartment_index % len(PALETTE)], "fill-opacity": 0.055,
            "stroke": PALETTE[compartment_index % len(PALETTE)], "stroke-opacity": 0.35, "stroke-dasharray": "4 4",
        })
        _text_block(group, state, "compartment-label-%s-%s" % (safe_id(pid), safe_id(name)), name,
                    x1 + 8, y1 + 3, max(20, x2 - x1 - 16), 19, 12, font_family, min_size=11, fill=MUTED)
    # Edges are routed to shape boundaries before any node shapes are painted.
    for edge in edges:
        source_info, target_info = positions[edge["source"]], positions[edge["target"]]
        if edge["source"] == edge["target"]:
            raise ValueError("Self-referencing mechanism edge %s is unsupported; declare distinct source/target nodes" % edge["id"])
        start = _boundary(source_info["cx"], source_info["cy"], target_info["cx"], target_info["cy"],
                          source_info["w"], source_info["h"], source_info["elliptical"])
        end = _boundary(target_info["cx"], target_info["cy"], source_info["cx"], source_info["cy"],
                        target_info["w"], target_info["h"], target_info["elliptical"])
        group = _el(parent, "g", {"id": state.new_id(_edge_id(pid, edge["id"])), "data-eid": edge["eid"]})
        _edge_line(group, edge["relation"], start, end, edge.get("putative", False))
        if edge.get("label"):
            mx, my = (start[0] + end[0]) / 2, (start[1] + end[1]) / 2
            label_w = min(150, max(40, _width(edge["label"], 12) + 10))
            _el(group, "rect", {"x": mx - label_w / 2, "y": my - 10, "width": label_w, "height": 20,
                                "fill": "#FFFFFF", "fill-opacity": 0.88, "rx": 3})
            _text_block(group, state, "edge-label-%s-%s" % (safe_id(pid), safe_id(edge["id"])), edge["label"],
                        mx, my - 9, label_w - 4, 18, 12, font_family, min_size=11, anchor="middle")
        state.content.append({"svg_id": _edge_id(pid, edge["id"]), "type": "edge", "panel_id": pid,
                              "edge_id": edge["id"], **_source_entry(edge["eid"], evidence)})
    for node in nodes:
        info = positions[node["id"]]
        group = _el(parent, "g", {"id": state.new_id(_node_id(pid, node["id"])), "data-eid": node["eid"]})
        common = {"fill": "#FFFFFF", "stroke": PALETTE[len(state.ids) % len(PALETTE)], "stroke-width": 2}
        if info["elliptical"]:
            _el(group, "ellipse", {"cx": info["cx"], "cy": info["cy"], "rx": info["w"] / 2, "ry": info["h"] / 2, **common})
        else:
            _el(group, "rect", {"x": info["cx"] - info["w"] / 2, "y": info["cy"] - info["h"] / 2,
                                "width": info["w"], "height": info["h"], "rx": 8 if node["kind"] == "process" else 3, **common})
        _text_block(group, state, "node-label-%s-%s" % (safe_id(pid), safe_id(node["id"])), node["label"],
                    info["cx"], info["cy"] - info["h"] / 2 + 7, info["w"] - 12, info["h"] - 14,
                    16, font_family, min_size=14, anchor="middle", weight="bold")
        state.content.append({"svg_id": _node_id(pid, node["id"]), "type": "node", "panel_id": pid,
                              "node_id": node["id"], **_source_entry(node["eid"], evidence)})
    legend_y = content_rect["y"] + content_rect["h"] - legend_h + 4
    if relations:
        legend = _el(parent, "g", {"id": state.new_id("legend-" + safe_id(pid))})
        row_start = content_rect["x"] + 12
        x = row_start
        row_width = 0.0
        for relation, label, label_w, item_w in legend_items:
            if row_width and row_width + item_w > max(80.0, content_rect["w"] - 24):
                legend_y += 26
                x = row_start
                row_width = 0.0
            _edge_line(legend, relation, (x, legend_y + 10), (x + 34, legend_y + 10), False)
            available_label = max(20.0, min(label_w, content_rect["x"] + content_rect["w"] - 12 - (x + 41)))
            _text_block(legend, state, "legend-%s-%s" % (safe_id(pid), relation), label,
                        x + 41, legend_y, available_label, 22, 12, font_family, min_size=11, fill=MUTED)
            x += item_w
            row_width += item_w
        legend_y += 26
    if putative:
        legend = _el(parent, "g", {"id": state.new_id("putative-legend-" + safe_id(pid))})
        for dash_start in (12, 24, 36):
            _el(legend, "line", {"x1": content_rect["x"] + dash_start, "y1": legend_y + 10,
                                 "x2": content_rect["x"] + dash_start + 7, "y2": legend_y + 10,
                                 "stroke": MUTED, "stroke-width": 2, "stroke-dasharray": "7 5", "data-explicit-dash": "true"})
        _text_block(legend, state, "putative-legend-label-" + safe_id(pid), "putative / hypothesized (dashed; not established causality)",
                    content_rect["x"] + 53, legend_y, max(20, min(360, content_rect["w"] - 65)), 22, 12, font_family,
                    min_size=11, fill=MUTED)
        legend_y += 26
    if has_scale:
        scale = panel["scale_bar"]
        group = _el(parent, "g", {"id": state.new_id("scale-bar-" + safe_id(pid)), "data-eid": scale["eid"]})
        x, y = content_rect["x"] + 16, legend_y + 12
        _el(group, "line", {"x1": x, "y1": y, "x2": x + 90, "y2": y, "stroke": INK, "stroke-width": 3})
        _el(group, "line", {"x1": x, "y1": y - 5, "x2": x, "y2": y + 5, "stroke": INK, "stroke-width": 2})
        _el(group, "line", {"x1": x + 90, "y1": y - 5, "x2": x + 90, "y2": y + 5, "stroke": INK, "stroke-width": 2})
        _text_block(group, state, "scale-bar-label-" + safe_id(pid), scale["label"], x + 45, y - 21,
                    130, 19, 12, font_family, min_size=11, anchor="middle")
        state.content.append({"svg_id": "scale-bar-" + safe_id(pid), "type": "scale_bar", "panel_id": pid,
                              **_source_entry(scale["eid"], evidence)})


def _display_number(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    number = _number(value, "resolved chart value")
    return format(number, ".10g")


def _nice_axis(low: float, high: float, include_zero: bool) -> Tuple[float, float, List[float]]:
    if include_zero:
        low, high = min(0.0, low), max(0.0, high)
    if low == high:
        pad = max(1.0, abs(low) * 0.1)
        low, high = low - pad, high + pad
        if include_zero:
            low, high = min(0.0, low), max(0.0, high)
    span = high - low
    raw_step = span / 5.0
    exponent = math.floor(math.log10(raw_step)) if raw_step > 0 else 0
    fraction = raw_step / (10 ** exponent)
    nice = 1 if fraction <= 1 else 2 if fraction <= 2 else 5 if fraction <= 5 else 10
    step = nice * (10 ** exponent)
    axis_low = math.floor(low / step) * step
    axis_high = math.ceil(high / step) * step
    ticks = []
    value = axis_low
    for _ in range(100):
        ticks.append(0.0 if abs(value) < step * 1e-9 else value)
        value += step
        if value > axis_high + step * 1e-7:
            break
    return axis_low, axis_high, ticks


def _render_chart(
    parent: ET.Element, state: _RenderState, panel: Mapping[str, Any], content_rect: Mapping[str, float],
    font_family: str, resolved: Mapping[str, Any],
) -> None:
    pid = safe_id(panel["id"])
    chart = panel["chart"]
    data = resolved["resolution"]
    categories, series = data["categories"], data["series"]
    if not categories or not series:
        raise ValueError("Resolved chart %s has no categories or series" % panel["id"])
    legend_rows = (len(series) + 2) // 3
    plot = {
        "x": content_rect["x"] + 76,
        "y": content_rect["y"] + 28 + legend_rows * 24,
        "w": max(60, content_rect["w"] - 100),
        "h": max(50, content_rect["h"] - 105 - legend_rows * 24),
    }
    all_values: List[float] = []
    for one_series in series:
        for value, error in zip(one_series["values"], one_series["errors"]):
            numeric = _number(value, "resolved chart value")
            all_values.append(numeric)
            if error is not None:
                err = _number(error, "resolved chart error")
                all_values.extend((numeric - err, numeric + err))
    low, high, ticks = _nice_axis(min(all_values), max(all_values), chart["type"] == "bar")
    def sy(value: float) -> float:
        return plot["y"] + plot["h"] - (value - low) / (high - low) * plot["h"]
    _el(parent, "rect", {"x": plot["x"], "y": plot["y"], "width": plot["w"], "height": plot["h"],
                         "fill": "#FCFCFC", "stroke": "#DDDDDD"})
    for index, tick in enumerate(ticks):
        y = sy(tick)
        _el(parent, "line", {"x1": plot["x"], "y1": y, "x2": plot["x"] + plot["w"], "y2": y,
                             "stroke": "#E5E5E5" if abs(tick) > 1e-12 else "#999999", "stroke-width": 1})
        _el(parent, "line", {"x1": plot["x"] - 5, "y1": y, "x2": plot["x"], "y2": y, "stroke": INK})
        _text_block(parent, state, "chart-%s-ytick-%d" % (pid, index), _display_number(tick),
                    plot["x"] - 8, y - 7, 64, 15, 11, font_family, min_size=11, anchor="end", fill=MUTED)
    _el(parent, "line", {"x1": plot["x"], "y1": plot["y"] + plot["h"], "x2": plot["x"] + plot["w"], "y2": plot["y"] + plot["h"],
                         "stroke": INK, "stroke-width": 1.4})
    _el(parent, "line", {"x1": plot["x"], "y1": plot["y"], "x2": plot["x"], "y2": plot["y"] + plot["h"],
                         "stroke": INK, "stroke-width": 1.4})
    band = plot["w"] / len(categories)
    centres = [plot["x"] + band * (i + 0.5) for i in range(len(categories))]
    rotate_labels = any(_width(str(category), 12) > band * 1.35 for category in categories)
    for index, (category, cx) in enumerate(zip(categories, centres)):
        _el(parent, "line", {"x1": cx, "y1": plot["y"] + plot["h"], "x2": cx, "y2": plot["y"] + plot["h"] + 5, "stroke": INK})
        label = str(category)
        if rotate_labels:
            _text_block(parent, state, "chart-%s-xtick-%d" % (pid, index), label,
                        0, -8, min(130, max(50, plot["h"] * 0.45)), 18, 12, font_family,
                        min_size=11, anchor="end", fill=MUTED,
                        transform="translate(%s %s) rotate(-32)" % (_fmt(cx), _fmt(plot["y"] + plot["h"] + 18)))
        else:
            _text_block(parent, state, "chart-%s-xtick-%d" % (pid, index), label,
                        cx, plot["y"] + plot["h"] + 8, max(20, band - 5), 37, 12, font_family,
                        min_size=11, anchor="middle", fill=MUTED)
    for series_index, one_series in enumerate(series):
        colour = PALETTE[series_index % len(PALETTE)]
        points: List[Tuple[float, float]] = []
        for category_index, value in enumerate(one_series["values"]):
            numeric = _number(value, "resolved chart value")
            cx = centres[category_index]
            if chart["type"] == "bar":
                group_width = band * 0.76
                bar_width = group_width / len(series)
                bx = cx - group_width / 2 + series_index * bar_width
                y0, y1 = sy(0.0), sy(numeric)
                value_id = "chart-%s-bar-%d-%d" % (pid, series_index, category_index)
                _el(parent, "rect", {"id": state.new_id(value_id), "x": bx + 1, "y": min(y0, y1),
                                     "width": max(1, bar_width - 2), "height": abs(y0 - y1),
                                     "fill": colour, "stroke": "none"})
                vx, vy = bx + bar_width / 2, min(y0, y1)
            else:
                vx, vy = cx, sy(numeric)
                points.append((vx, vy))
                value_id = "chart-%s-point-%d-%d" % (pid, series_index, category_index)
                _el(parent, "circle", {"id": state.new_id(value_id), "cx": vx, "cy": vy, "r": 4,
                                       "fill": colour, "stroke": "#FFFFFF", "stroke-width": 1})
            error = one_series["errors"][category_index]
            label_anchor_y = vy
            if error is not None:
                err = _number(error, "resolved chart error")
                top, bottom = sy(numeric + err), sy(numeric - err)
                label_anchor_y = min(vy, top)
                _el(parent, "line", {"id": state.new_id("chart-%s-error-%d-%d" % (pid, series_index, category_index)),
                                     "x1": vx, "y1": top, "x2": vx, "y2": bottom, "stroke": INK, "stroke-width": 1.2})
                _el(parent, "line", {"x1": vx - 4, "y1": top, "x2": vx + 4, "y2": top, "stroke": INK})
                _el(parent, "line", {"x1": vx - 4, "y1": bottom, "x2": vx + 4, "y2": bottom, "stroke": INK})
            if chart.get("show_values", False):
                _text_block(parent, state, "chart-%s-value-%d-%d" % (pid, series_index, category_index),
                            _display_number(value), vx, max(plot["y"], label_anchor_y - 20), max(38, bar_width if chart["type"] == "bar" else band),
                            18, 11, font_family, min_size=11, anchor="middle", fill=INK)
            row = next(item for item in data["row_map"] if item["series_index"] == series_index and item["category_index"] == category_index)
            state.content.append({"svg_id": value_id, "type": "chart_value", "panel_id": panel["id"],
                                  "source_file": data["source_file"], "row_map": row,
                                  "resolution_digest": resolved["digest"]})
        if chart["type"] == "line" and points:
            _el(parent, "polyline", {"id": state.new_id("chart-%s-line-%d" % (pid, series_index)),
                                     "points": " ".join("%s,%s" % (_fmt(x), _fmt(y)) for x, y in points),
                                     "fill": "none", "stroke": colour, "stroke-width": 2.5, "stroke-linejoin": "round"})
    for index, one_series in enumerate(series):
        row, col = divmod(index, 3)
        x = content_rect["x"] + 12 + col * max(150, content_rect["w"] / 3)
        y = content_rect["y"] + row * 24
        _el(parent, "rect", {"x": x, "y": y + 4, "width": 14, "height": 14, "fill": PALETTE[index % len(PALETTE)]})
        _text_block(parent, state, "chart-%s-legend-%d" % (pid, index), one_series["name"],
                    x + 20, y, max(70, content_rect["w"] / 3 - 30), 22, 12, font_family, min_size=11, fill=MUTED)
    error_kind = data.get("error_kind", "none")
    if error_kind != "none" and data.get("row_map"):
        counts = sorted({int(row["n"]) for row in data["row_map"]})
        count_text = "n=%s/cell" % (str(counts[0]) if len(counts) == 1 else "%d–%d" % (counts[0], counts[-1]))
        if error_kind == "source_column":
            note = "Error bars: source-reported column"
        else:
            label = {"sd": "SD", "se": "SE", "ci95": "approx. 95% CI (1.96×SE)"}[error_kind]
            aggregation = data["row_map"][0].get("aggregation", "none")
            prefix = "Mean ± " if aggregation == "mean" else "Error bars: "
            note = prefix + label + ", " + count_text
        _text_block(parent, state, "chart-%s-error-definition" % pid, note,
                    content_rect["x"] + 12, content_rect["y"] + legend_rows * 24 + 2,
                    max(120, content_rect["w"] - 24), 20, 11, font_family, min_size=11, fill=MUTED)
    unit = data.get("unit", "")
    y_label = data.get("y_label", "") + ((" (" + unit + ")") if unit else "")
    _text_block(parent, state, "chart-%s-ylabel" % pid, y_label, 0, -13,
                max(45, plot["h"]), 24, 13, font_family, min_size=11, anchor="middle",
                transform="translate(%s %s) rotate(-90)" % (_fmt(content_rect["x"] + 15), _fmt(plot["y"] + plot["h"] / 2)))
    _text_block(parent, state, "chart-%s-xlabel" % pid, data.get("x_label", ""),
                plot["x"] + plot["w"] / 2, content_rect["y"] + content_rect["h"] - 20,
                plot["w"], 20, 13, font_family, min_size=11, anchor="middle")
    if data.get("error_note"):
        state.warn("Panel %s: %s" % (panel["id"], data["error_note"]))


def _render_text_panel(parent: ET.Element, state: _RenderState, panel: Mapping[str, Any], content_rect: Mapping[str, float],
                       font_family: str, evidence: Mapping[str, Any]) -> None:
    items = panel["items"]
    item_h = content_rect["h"] / len(items)
    for index, item in enumerate(items):
        identifier = "text-%s-%d" % (safe_id(panel["id"]), index)
        cy = content_rect["y"] + index * item_h
        _el(parent, "circle", {"cx": content_rect["x"] + 11, "cy": cy + 14, "r": 3.5, "fill": PALETTE[index % len(PALETTE)]})
        _text_block(parent, state, identifier, item["text"], content_rect["x"] + 23, cy + 3,
                    max(20, content_rect["w"] - 31), max(18, item_h - 6), 16, font_family, min_size=14)
        state.content.append({"svg_id": identifier, "type": "text", "panel_id": panel["id"], "item_index": index,
                              **_source_entry(item["eid"], evidence)})


def _render_panel(parent: ET.Element, state: _RenderState, panel: Mapping[str, Any], rect: Mapping[str, float],
                  font_family: str, evidence: Mapping[str, Any], chart: Optional[Mapping[str, Any]],
                  fallback_eid: str = "") -> Dict[str, Any]:
    group = _el(parent, "g", {"id": state.new_id(_panel_id(panel["id"])), "data-role": panel["role"], "data-kind": panel["kind"]})
    _el(group, "rect", {"x": rect["x"], "y": rect["y"], "width": rect["w"], "height": rect["h"],
                        "rx": 8, "fill": "#FFFFFF", "stroke": "#BBBBBB", "stroke-width": 1.2})
    if panel.get("title"):
        _text_block(group, state, "title-" + safe_id(panel["id"]), panel["title"], rect["x"] + 12, rect["y"] + 8,
                    rect["w"] - 24, 29, 18, font_family, min_size=14, weight="bold")
    panel_header = 43.0 if panel.get("title") else 10.0
    content = {"x": rect["x"] + 10, "y": rect["y"] + panel_header, "w": rect["w"] - 20,
               "h": max(12, rect["h"] - panel_header - 9)}
    if panel["kind"] in ("mechanism", "flow"):
        _render_mechanism(group, state, panel, rect, content, font_family, evidence)
    elif panel["kind"] == "text":
        _render_text_panel(group, state, panel, content, font_family, evidence)
    else:
        if chart is None:
            raise ValueError("Missing resolved chart for panel %s" % panel["id"])
        _render_chart(group, state, panel, content, font_family, chart)
    # Nodes/items/chart cells retain their more precise mappings separately.
    # A panel without an explicit binding inherits only the evidence already
    # declared for narrative of the same role; no new evidence is inferred.
    declared_eid = panel.get("eid") or fallback_eid
    if declared_eid:
        eid = _eid(declared_eid, evidence, "panel.%s" % panel["id"])
        state.content.append({"svg_id": _panel_id(panel["id"]), "type": "panel", "panel_id": panel["id"],
                              **_source_entry(eid, evidence)})
    else:
        state.content.append({"svg_id": _panel_id(panel["id"]), "type": "panel", "source": "spec.panels", "panel_id": panel["id"]})
    return {"id": panel["id"], "role": panel["role"], "kind": panel["kind"], "svg_id": _panel_id(panel["id"]),
            "x": rect["x"], "y": rect["y"], "width": rect["w"], "height": rect["h"]}


def _build_abstract(spec: Mapping[str, Any], input_dir: str, evidence: Mapping[str, Any]) -> Dict[str, Any]:
    canvas, layout_name = _validate_abstract(spec, evidence)
    state = _RenderState()
    width, height = canvas["width"], canvas["height"]
    root = ET.Element(_tag("svg"), {
        "width": _fmt(width), "height": _fmt(height), "viewBox": "0 0 %s %s" % (_fmt(width), _fmt(height)), "version": "1.1",
    })
    defs = _defs(root)
    for relation in ("activates", "transport"):
        _marker(defs, "ga-arrow-" + relation, RELATION_COLOURS[relation])
    _marker(defs, "ga-inhibition", RELATION_COLOURS["inhibits"], True)
    _marker(defs, "ga-reading-arrow", "#999999")
    background = _layer(root, "layer-background", "Background")
    _el(background, "rect", {"id": "canvas-background", "x": 0, "y": 0, "width": width, "height": height, "fill": canvas["background"]})
    title = spec.get("title")
    if title:
        layer = _layer(root, "layer-title", "Title")
        title_height = max(46.0, 58.0 * height / 900.0)
        _text_block(layer, state, "figure-title", title["text"], width / 2, 23 * height / 900.0,
                    width - 90 * width / 1600.0, title_height, 30, canvas["font_family"],
                    min_size=20, weight="bold", anchor="middle")
        state.content.append({"svg_id": "figure-title", "type": "title", **_source_entry(title["eid"], evidence)})
    rects = _role_rectangles(layout_name, bool(title), width, height)
    method_panels = [p for p in spec["panels"] if p["role"] == "method" and p["kind"] in ("mechanism", "flow")]
    if layout_name == "hero" and method_panels:
        # A mechanism gets a wider central visual than a chart-only method panel.
        fraction = 0.57
        width = rects["problem"]["w"]
        left, gap = rects["method"]["x"], 18.0
        rects["method"]["w"] = width * fraction - gap / 2
        rects["result"]["x"] = left + width * fraction + gap / 2
        rects["result"]["w"] = width * (1 - fraction) - gap / 2
    connectors = _layer(root, "layer-reading-order", "Reading order (layout connectors, not causal claims)")
    _reading_connectors(connectors, rects, layout_name)
    resolved: Dict[str, Any] = {}
    for panel in spec["panels"]:
        if panel["kind"] == "chart":
            resolved[panel["id"]] = _chart_resolution(panel, input_dir)
    layers = {role: _layer(root, "layer-" + role, ROLE_LABELS[role].title()) for role in ROLES}
    layout_panels: List[Dict[str, Any]] = []
    narrative = spec.get("narrative", {})
    for role in ROLES:
        rect = rects[role]
        parent = layers[role]
        _el(parent, "rect", {"id": "role-bg-" + role, "x": rect["x"], "y": rect["y"], "width": rect["w"], "height": rect["h"],
                             "rx": 12, "fill": "#F5F7F8" if role != "result" else "#F4F9F8",
                             "stroke": "#D3D8DA", "stroke-width": 1})
        _text_block(parent, state, "role-heading-" + role, ROLE_LABELS[role], rect["x"] + 12, rect["y"] + 6,
                    130, 23, 14, canvas["font_family"], min_size=14, weight="bold", fill=MUTED)
        header_h = 32.0
        if role in narrative:
            item = narrative[role]
            available_panels = [p for p in spec["panels"] if p["role"] == role]
            narrative_h = min(66.0, max(24.0, rect["h"] * 0.30)) if available_panels else rect["h"] - 38
            if item.get("status") == "not_in_material":
                text = "Not in material: " + item["reason"]
                eid = ""
            else:
                text, eid = item["text"], item["eid"]
            _text_block(parent, state, "narrative-" + role, text, rect["x"] + 145, rect["y"] + 5,
                        rect["w"] - 158, narrative_h, 15, canvas["font_family"], min_size=14)
            entry = {"svg_id": "narrative-" + role, "type": "narrative", "role": role}
            if eid:
                entry.update(_source_entry(eid, evidence))
            else:
                entry.update({"status": "not_in_material", "reason": item["reason"]})
            state.content.append(entry)
            header_h = max(header_h, narrative_h + 7)
        role_panels = [p for p in spec["panels"] if p["role"] == role]
        available_h = max(20, rect["h"] - header_h - 10)
        each_h = available_h / len(role_panels) if role_panels else 0
        for index, panel in enumerate(role_panels):
            panel_rect = {"x": rect["x"] + 8, "y": rect["y"] + header_h + index * each_h,
                          "w": rect["w"] - 16, "h": max(20, each_h - 6)}
            fallback_eid = narrative.get(role, {}).get("eid", "")
            layout_panels.append(_render_panel(parent, state, panel, panel_rect, canvas["font_family"], evidence,
                                                resolved.get(panel["id"]), fallback_eid=fallback_eid))
    changes: List[Dict[str, Any]] = [{
        "operation": "source_version", "mode": "abstract", "schema_version": spec["schema_version"],
        "spec_digest": hashlib.sha256(canonical_json(spec).encode("utf-8")).hexdigest(),
        "decision": "Rendered only Agent-declared narrative, evidence bindings, mechanisms, text, and resolved chart data.",
    }, {
        "operation": "layout", "layout": layout_name, "decision": "Role-based deterministic placement; dashed grey connectors indicate reading order only.",
        "exports_deferred_to": "export_svg.py",
    }]
    for pid, item in resolved.items():
        changes.append({"operation": "resolve_chart", "panel_id": pid, "source_file": item["resolution"]["source_file"],
                        "resolution_digest": item["digest"], "decision": "Values and row_map copied from data.resolve_chart without numerical edits."})
    for item in state.truncated:
        changes.append({"operation": "text_fit", "target": item["element_id"], "before": item["full_text"],
                        "after": item["displayed_text"], "reason": item["reason"], "eid": ""})
    layout = {
        "schema_version": spec["schema_version"], "mode": "abstract", "canvas": canvas,
        "layout": layout_name, "roles": {role: dict(rects[role]) for role in ROLES}, "panels": layout_panels,
        "warnings": state.warnings, "truncated": state.truncated,
        "render_policy": {"minimum_body_px": 14, "minimum_caption_tick_px": 11, "palette": "Okabe-Ito",
                          "rasterized_new_content": False, "scale_bars": "spec-declared only"},
    }
    return {"root": root, "state": state, "layout": layout, "changes": changes,
            "resolved": resolved, "source_mode": "abstract"}


def _canonical_element(element: ET.Element) -> str:
    """Canonical semantic XML for preservation checks (not a byte-hash of source)."""
    def normalize(node: ET.Element) -> Any:
        return {
            "tag": node.tag if isinstance(node.tag, str) else repr(node.tag),
            "attributes": sorted((str(key), value) for key, value in node.attrib.items()),
            "text": node.text,
            "children": [normalize(child) for child in list(node)],
            "tail": node.tail,
        }
    return canonical_json(normalize(element))


def _fingerprint(element: ET.Element) -> str:
    return hashlib.sha256(_canonical_element(element).encode("utf-8")).hexdigest()


def _id_occurrences(root: ET.Element) -> Dict[str, List[ET.Element]]:
    found: Dict[str, List[ET.Element]] = {}
    for element in root.iter():
        identifier = element.get("id") if isinstance(element.tag, str) else None
        if identifier is not None:
            found.setdefault(identifier, []).append(element)
    return found


def _parent_map(root: ET.Element) -> Dict[ET.Element, ET.Element]:
    return {child: parent for parent in root.iter() for child in list(parent)}


def _operation_type(operation: Mapping[str, Any]) -> str:
    value = operation.get("type", operation.get("op"))
    if value not in ("set_text", "set_fill", "set_stroke", "set_marker", "move", "delete"):
        raise ValueError("Unsupported edit operation %r" % value)
    return value


def _operation_target(operation: Mapping[str, Any]) -> str:
    value = operation.get("target", operation.get("target_id", operation.get("id")))
    return _string(value, "operation target id")


def _op_provenance(operation: Mapping[str, Any], source_file: str, source_hash: str,
                   evidence: Mapping[str, Any]) -> Dict[str, Any]:
    eid = operation.get("eid")
    if eid is not None:
        _eid(eid, evidence, "edit operation")
    source: Dict[str, Any] = {"source_file": source_file, "sha256": source_hash, "target_id": _operation_target(operation)}
    if eid:
        source.update(_source_entry(eid, evidence))
    if operation.get("locator") is not None:
        source["locator"] = _string(operation["locator"], "operation.locator")
    return {"reason": _string(operation.get("reason", ""), "operation.reason", allow_empty=True),
            "eid": eid or "", "source": source}


def _add_marker_definition(root: ET.Element, operation: Mapping[str, Any], marker_id: str) -> None:
    if operation.get("allow_new_definition") is not True:
        raise ValueError("Marker %s does not exist; set allow_new_definition=true and provide an XML definition" % marker_id)
    definition = operation.get("definition")
    if not isinstance(definition, str):
        raise ValueError("New marker definition must be an explicit SVG marker XML string")
    try:
        marker = ET.fromstring(definition)
    except ET.ParseError as exc:
        raise ValueError("Invalid marker definition XML: %s" % exc) from exc
    if _local(marker.tag) != "marker" or marker.get("id") != marker_id:
        raise ValueError("Marker definition must be <marker id=%r>" % marker_id)
    if marker_id in _id_occurrences(root):
        raise ValueError("Marker id collision: %s" % marker_id)
    _defs(root).append(marker)


def _apply_svg_operations(root: ET.Element, operations: Sequence[Any], source_file: str, source_hash: str,
                          evidence: Mapping[str, Any]) -> Tuple[List[Dict[str, Any]], set]:
    records: List[Dict[str, Any]] = []
    touched: set = set()
    for index, operation_value in enumerate(operations):
        if not isinstance(operation_value, dict):
            raise ValueError("edit.operations[%d] must be an object" % index)
        operation = operation_value
        kind = _operation_type(operation)
        target_id = _operation_target(operation)
        matches = _id_occurrences(root).get(target_id, [])
        if len(matches) != 1:
            raise ValueError("Edit operation %d target %r matched %d elements; exactly one is required" % (index, target_id, len(matches)))
        target = matches[0]
        before_fp = _fingerprint(target)
        provenance = _op_provenance(operation, source_file, source_hash, evidence)
        before: Any
        after: Any
        if kind == "set_text":
            value = _string(operation.get("text"), "set_text.text", allow_empty=True)
            before = "".join(target.itertext())
            if _local(target.tag) == "tspan":
                host = target
            else:
                hosts = [node for node in target.iter() if _local(node.tag) == "text"]
                if len(hosts) != 1:
                    raise ValueError("set_text target %s must contain exactly one visible <text> host" % target_id)
                host = hosts[0]
            text_nodes = [node for node in host.iter() if _local(node.tag) in ("text", "tspan")]
            tspans = [node for node in text_nodes if _local(node.tag) == "tspan"]
            if tspans:
                # Preserve every existing tspan and its style.  Put replacement
                # content in the first tspan rather than bypassing that style by
                # placing all new text directly on the parent <text> element.
                host.text = ""
                tspans[0].text = value
                for node in tspans:
                    node.tail = ""
                for node in tspans[1:]:
                    node.text = ""
            else:
                host.text = value
            after = re.sub(r"\s+", " ", "".join(target.itertext())).strip()
            if after != re.sub(r"\s+", " ", value).strip():
                raise ValueError("set_text target %s did not produce the requested visible text" % target_id)
        elif kind in ("set_fill", "set_stroke"):
            prop = "fill" if kind == "set_fill" else "stroke"
            value = _string(operation.get("value", operation.get(prop)), "set_%s value" % prop)
            drawable_tags = {"path", "rect", "circle", "ellipse", "polygon", "polyline", "line", "text"}
            if _local(target.tag) in drawable_tags:
                drawables = [target]
            else:
                drawables = [node for node in target.iter() if _local(node.tag) in drawable_tags]
            if not drawables:
                raise ValueError("%s target %s contains no visible drawable element" % (kind, target_id))
            before_values = {}
            for node in drawables:
                node_key = node.get("id") or "%s[%d]" % (_local(node.tag), drawables.index(node))
                before_values[node_key] = _style_get(node, prop) or node.get(prop)
                node.set(prop, value)
                _style_set(node, prop, value)
                actual = _style_get(node, prop) or node.get(prop)
                actual_value = re.sub(r"\s*!important\s*$", "", actual or "").strip()
                if actual_value != value:
                    raise ValueError("%s did not take effect on %s in target %s" % (kind, node_key, target_id))
            before = before_values.get(target_id) if len(drawables) == 1 and target_id in before_values else before_values
            after = value
        elif kind == "set_marker":
            reference = _string(operation.get("marker"), "set_marker.marker")
            match = re.fullmatch(r"(?:url\(\s*#([^\s)]+)\s*\)|#?([^\s]+))", reference)
            if not match:
                raise ValueError("set_marker.marker must be an id, #id, or url(#id)")
            marker_id = match.group(1) or match.group(2)
            marker_matches = [node for node in _id_occurrences(root).get(marker_id, []) if _local(node.tag) == "marker"]
            if len(marker_matches) == 0:
                _add_marker_definition(root, operation, marker_id)
                marker_matches = [node for node in _id_occurrences(root).get(marker_id, []) if _local(node.tag) == "marker"]
            if len(marker_matches) != 1:
                raise ValueError("Marker reference %s must resolve to exactly one marker element" % marker_id)
            marker_prop = operation.get("position", "marker-end")
            if marker_prop not in ("marker-start", "marker-mid", "marker-end"):
                raise ValueError("set_marker.position must be marker-start/mid/end")
            before = _style_get(target, marker_prop) or target.get(marker_prop)
            after = "url(#%s)" % marker_id
            target.set(marker_prop, after)
            _style_set(target, marker_prop, after)
        elif kind == "move":
            dx = _number(operation.get("dx"), "move.dx")
            dy = _number(operation.get("dy"), "move.dy")
            before = target.get("transform", "")
            addition = "translate(%s %s)" % (_fmt(dx), _fmt(dy))
            after = (before + " " + addition).strip()
            target.set("transform", after)
        else:
            if operation.get("allow_delete") is not True:
                raise ValueError("delete operation on %s requires explicit allow_delete=true" % target_id)
            parents = _parent_map(root)
            if target not in parents:
                raise ValueError("Cannot delete the SVG root")
            before = _canonical_element(target)
            parents[target].remove(target)
            after = None
        record = {"operation_index": index, "operation": kind, "target": target_id,
                  "before": before, "after": after, **provenance,
                  "before_xml_sha256": before_fp,
                  "after_xml_sha256": None if kind == "delete" else _fingerprint(target)}
        records.append(record)
        touched.add(target_id)
        # set_text can intentionally alter nested tspans, and delete removes a
        # subtree.  Their descendants are therefore inside the declared target's
        # authorized scope; unrelated sibling IDs remain strictly checked.
        for descendant in target.iter():
            descendant_id = descendant.get("id") if isinstance(descendant.tag, str) else None
            if descendant_id:
                touched.add(descendant_id)
    return records, touched


def _inline_svg_images(root: ET.Element, source: Path, input_dir: str) -> Tuple[List[Dict[str, Any]], set]:
    records: List[Dict[str, Any]] = []
    touched: set = set()
    allowed_root = Path(input_dir).resolve()
    parents = _parent_map(root)
    for image in root.iter():
        if _local(image.tag) != "image":
            continue
        for attr in list(image.attrib):
            if _local(attr) != "href":
                continue
            value = image.attrib[attr]
            parsed = urllib.parse.urlsplit(value)
            if not value or value.startswith(("data:", "#")) or parsed.scheme or parsed.netloc:
                continue
            relative = urllib.parse.unquote(parsed.path)
            candidate = (source.parent / relative).resolve()
            try:
                candidate.relative_to(allowed_root)
            except ValueError as exc:
                raise ValueError("Relative SVG image escapes input_dir: %s" % value) from exc
            if not candidate.is_file():
                raise FileNotFoundError("SVG image resource not found: %s" % relative)
            payload = candidate.read_bytes()
            mime = mimetypes.guess_type(candidate.name)[0] or "application/octet-stream"
            uri = "data:%s;base64,%s" % (mime, base64.b64encode(payload).decode("ascii"))
            image.set(attr, uri)
            if image.get("id"):
                touched.add(image.get("id"))
            # An ancestor's canonical XML necessarily contains the changed href.
            # Authorize precisely this resource-inlining lineage, including for
            # images without their own id; all other ancestors remain checked.
            parent = parents.get(image)
            while parent is not None:
                if parent.get("id"):
                    touched.add(parent.get("id"))
                parent = parents.get(parent)
            records.append({"operation": "inline_image_resource", "target": image.get("id"),
                            "source_file": source.name, "resource": candidate.relative_to(allowed_root).as_posix(),
                            "before": value, "after": "data:%s;base64,<sha256:%s>" % (mime, sha256_bytes(payload)),
                            "bytes": len(payload), "reason": "Embed relative image as data URI to prevent resource loss.", "eid": ""})
    return records, touched


def _raster_dimensions(path: Path) -> Tuple[int, int, str]:
    pillow_error = None
    try:
        from PIL import Image  # type: ignore
        try:
            with Image.open(str(path)) as image:
                return int(image.width), int(image.height), "Pillow"
        except Exception as exc:
            pillow_error = exc
    except ImportError:
        pass
    suffix = path.suffix.casefold()
    try:
        if suffix == ".png":
            with path.open("rb") as handle:
                header = handle.read(24)
            if len(header) != 24 or header[:8] != b"\x89PNG\r\n\x1a\n" or header[12:16] != b"IHDR":
                raise ValueError("Invalid PNG/IHDR header")
            width, height = struct.unpack(">II", header[16:24])
        else:
            sof = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
            with path.open("rb") as handle:
                if handle.read(2) != b"\xff\xd8":
                    raise ValueError("Invalid JPEG SOI")
                while True:
                    prefix = handle.read(1)
                    if not prefix:
                        raise ValueError("JPEG dimensions not found")
                    if prefix != b"\xff":
                        continue
                    marker = handle.read(1)
                    while marker == b"\xff":
                        marker = handle.read(1)
                    if not marker or marker[0] in {0xD8, 0xD9} or 0xD0 <= marker[0] <= 0xD7:
                        continue
                    size_bytes = handle.read(2)
                    if len(size_bytes) != 2:
                        raise ValueError("Truncated JPEG segment")
                    size = struct.unpack(">H", size_bytes)[0]
                    if size < 2:
                        raise ValueError("Invalid JPEG segment length")
                    if marker[0] in sof:
                        data = handle.read(5)
                        if len(data) != 5:
                            raise ValueError("Truncated JPEG SOF")
                        height, width = struct.unpack(">HH", data[1:5])
                        break
                    handle.seek(size - 2, 1)
        if width < 1 or height < 1:
            raise ValueError("Raster has zero dimensions")
        return width, height, "standard-library header parser"
    except Exception as exc:
        if pillow_error is not None:
            raise ValueError("Pillow: %s; standard parser: %s" % (pillow_error, exc)) from exc
        raise


def _overlay_geometry(overlay: Mapping[str, Any], width: float, height: float, raster: bool) -> Dict[str, float]:
    kind = overlay.get("type")
    if kind not in ("label", "arrow", "rect", "inhibition"):
        raise ValueError("Unsupported overlay type %r" % kind)
    identifier = _string(overlay.get("id"), "overlay.id")
    keys = {"label": ("x", "y"), "rect": ("x", "y", "width", "height"),
            "arrow": ("x", "y", "x2", "y2"), "inhibition": ("x", "y", "x2", "y2")}[kind]
    values = {key: _number(overlay.get(key), "overlay %s.%s" % (identifier, key)) for key in keys}
    for optional in ("width", "height", "font_size", "x2", "y2"):
        if optional in overlay and optional not in values:
            values[optional] = _number(overlay[optional], "overlay %s.%s" % (identifier, optional))
    if values.get("width", 1) < 0 or values.get("height", 1) < 0:
        raise ValueError("Overlay width/height must be non-negative")
    if raster:
        for key, limit in (("x", width), ("x2", width), ("y", height), ("y2", height)):
            if key in values and not 0 <= values[key] <= limit:
                raise ValueError("Raster overlay %s.%s is outside source pixel coordinates" % (identifier, key))
        if kind == "rect" and (values["x"] + values["width"] > width or values["y"] + values["height"] > height):
            raise ValueError("Raster overlay rectangle %s exceeds source dimensions" % identifier)
    return values


def _ensure_overlay_markers(root: ET.Element) -> Tuple[str, str]:
    ids = _id_occurrences(root)
    arrow_id = "ga-overlay-arrow"
    suffix = 0
    while arrow_id in ids:
        suffix += 1
        arrow_id = "ga-overlay-arrow-%d" % suffix
    marker = _el(_defs(root), "marker", {"id": arrow_id, "viewBox": "0 0 10 10", "refX": 9, "refY": 5,
                                         "markerWidth": 7, "markerHeight": 7, "orient": "auto", "markerUnits": "strokeWidth"})
    _el(marker, "path", {"d": "M 0 0 L 10 5 L 0 10 z", "fill": "#0072B2"})
    return arrow_id, "overlay-definitions"


def _render_overlays(root: ET.Element, overlays: Sequence[Any], state: _RenderState, width: float, height: float,
                     font_family: str, evidence: Mapping[str, Any], source_file: str, raster: bool) -> Tuple[List[Dict[str, Any]], set]:
    if not overlays:
        return [], set()
    existing = _id_occurrences(root)
    for overlay in overlays:
        if not isinstance(overlay, dict):
            raise ValueError("Every overlay must be an object")
        identifier = _string(overlay.get("id"), "overlay.id")
        if identifier in existing:
            raise ValueError("Overlay id %s collides with a source or earlier overlay id" % identifier)
        existing[identifier] = [ET.Element("placeholder")]
    arrow_id = None
    if any(item.get("type") in ("arrow", "inhibition") for item in overlays):
        arrow_id, _ = _ensure_overlay_markers(root)
    layer = _layer(root, "layer-editable-overlays", "Editable overlays")
    records: List[Dict[str, Any]] = []
    touched = set()
    for index, overlay in enumerate(overlays):
        identifier = overlay["id"]
        kind = overlay["type"]
        values = _overlay_geometry(overlay, width, height, raster)
        eid = overlay.get("eid")
        if eid is not None:
            _eid(eid, evidence, "overlay.%s" % identifier)
        reason = _string(overlay.get("reason", ""), "overlay.%s.reason" % identifier, allow_empty=True)
        fill = _string(overlay.get("fill", "none"), "overlay.%s.fill" % identifier)
        stroke = _string(overlay.get("stroke", "#0072B2"), "overlay.%s.stroke" % identifier)
        font_size = values.get("font_size", 18.0)
        if font_size < 11:
            raise ValueError("Overlay font_size must be at least 11 px")
        group = _el(layer, "g", {"id": state.new_id(identifier), "data-overlay-type": kind})
        if kind == "rect":
            _el(group, "rect", {"x": values["x"], "y": values["y"], "width": values["width"], "height": values["height"],
                                "fill": fill, "stroke": stroke, "stroke-width": 2})
            if overlay.get("text"):
                _text_block(group, state, identifier + "-text", overlay["text"], values["x"] + values["width"] / 2, values["y"] + 3,
                            max(0, values["width"] - 10), max(1, values["height"] - 6), font_size, font_family,
                            min_size=14, anchor="middle", fill=INK)
        elif kind in ("arrow", "inhibition"):
            start, end = (values["x"], values["y"]), (values["x2"], values["y2"])
            attrs: Dict[str, Any] = {"x1": start[0], "y1": start[1], "x2": end[0], "y2": end[1],
                                     "stroke": stroke, "stroke-width": 2.2, "fill": "none"}
            _el(group, "line", attrs)
            dx, dy = end[0] - start[0], end[1] - start[1]
            length = math.hypot(dx, dy)
            if length == 0:
                raise ValueError("Directional overlay %s has coincident endpoints" % identifier)
            ux, uy = dx / length, dy / length
            if kind == "arrow":
                base_x, base_y = end[0] - ux * 12, end[1] - uy * 12
                px, py = -uy * 5.5, ux * 5.5
                points = [(end[0], end[1]), (base_x + px, base_y + py), (base_x - px, base_y - py)]
                _el(group, "polygon", {"points": " ".join("%s,%s" % (_fmt(x), _fmt(y)) for x, y in points),
                                        "fill": stroke, "stroke": "none", "data-terminal": "arrow"})
            else:
                px, py = -uy * 9, ux * 9
                _el(group, "line", {"x1": end[0] - px, "y1": end[1] - py, "x2": end[0] + px, "y2": end[1] + py,
                                    "stroke": stroke, "stroke-width": 2.2, "data-terminal": "inhibition"})
            if overlay.get("text"):
                _text_block(group, state, identifier + "-text", overlay["text"],
                            (start[0] + end[0]) / 2, (start[1] + end[1]) / 2 - 24, values.get("width", 180), 22,
                            font_size, font_family, min_size=14, anchor="middle", fill=fill if fill != "none" else INK)
        else:
            text = _string(overlay.get("text"), "label overlay text")
            box_w = values.get("width", min(300, max(60, width - values["x"])))
            box_h = values.get("height", font_size * 1.6)
            _text_block(group, state, identifier + "-text", text, values["x"], values["y"], box_w, box_h,
                        font_size, font_family, min_size=14, fill=fill if fill != "none" else INK)
        provenance = _source_entry(eid, evidence) if eid else {"eid": "", "source_file": source_file, "locator": "", "quote": ""}
        records.append({"operation": "overlay", "operation_index": index, "target": identifier,
                        "before": None, "after": {"type": kind, **values},
                        "reason": reason, "eid": eid or "", "source": {"source_file": source_file, "target_id": identifier},
                        "before_xml_sha256": None, "after_xml_sha256": _fingerprint(group)})
        entry = {"svg_id": identifier, "type": "overlay", "overlay_type": kind, "reason": reason}
        entry.update(provenance)
        state.content.append(entry)
        touched.add(identifier)
    return records, touched


def _preservation_report(before: ET.Element, after: ET.Element, allowed: set, structural: set,
                         ancestors: set, resource_ids: set) -> Dict[str, Any]:
    original = _id_occurrences(before)
    final = _id_occurrences(after)
    elements: List[Dict[str, Any]] = []
    violations: List[Dict[str, Any]] = []
    checked = 0
    unchanged = 0
    for identifier, old_nodes in original.items():
        new_nodes = final.get(identifier, [])
        for ordinal, old in enumerate(old_nodes):
            entry: Dict[str, Any] = {"id": identifier, "occurrence": ordinal + 1}
            if identifier in allowed:
                entry["status"] = "operation_target_deleted" if not new_nodes else "authorized_operation_target"
            elif ordinal >= len(new_nodes):
                entry["status"] = "unexpected_missing"
                violations.append(entry.copy())
            elif identifier in structural:
                entry["status"] = "authorized_structural_container"
            elif identifier in resource_ids:
                entry["status"] = "authorized_resource_inlining"
            elif identifier in ancestors:
                entry["status"] = "affected_ancestor_of_target"
            else:
                before_hash, after_hash = _fingerprint(old), _fingerprint(new_nodes[ordinal])
                checked += 1
                entry["before_canonical_sha256"] = before_hash
                entry["after_canonical_sha256"] = after_hash
                if before_hash == after_hash:
                    unchanged += 1
                    entry["status"] = "unchanged"
                else:
                    entry["status"] = "unexpected_change"
                    violations.append(entry.copy())
            elements.append(entry)
    return {"method": "Recursive canonical semantic XML (expanded names, sorted attributes, text/tail/child order)",
            "non_target_checked_count": checked, "unchanged_non_target_count": unchanged,
            "violation_count": len(violations), "violations": violations, "elements": elements}


def _build_edit_svg(spec: Mapping[str, Any], input_dir: str, source: Path, evidence: Mapping[str, Any]) -> Dict[str, Any]:
    source_bytes = source.read_bytes()
    source_hash = sha256_bytes(source_bytes)
    relative = source.relative_to(Path(input_dir).resolve()).as_posix()
    try:
        parser = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True, insert_pis=True))
        original = ET.fromstring(source_bytes, parser=parser)
    except (ET.ParseError, ValueError) as exc:
        raise ValueError("Cannot parse source SVG %s: %s" % (relative, exc)) from exc
    if _local(original.tag) != "svg":
        raise ValueError("Edit source root is not SVG")
    root = copy.deepcopy(original)
    operations = spec["edit"].get("operations", [])
    overlays = spec["edit"].get("overlays", [])
    if not isinstance(operations, list) or not isinstance(overlays, list):
        raise ValueError("edit.operations and edit.overlays must be arrays")
    resource_records, resource_ids = _inline_svg_images(root, source, input_dir)
    operation_records, touched = _apply_svg_operations(root, operations, relative, source_hash, evidence)
    state = _RenderState()
    canvas = _canvas(spec)
    viewbox = root.get("viewBox", "0 0 1600 900").replace(",", " ").split()
    try:
        width = float(viewbox[2]) if len(viewbox) == 4 else float(re.sub(r"[^0-9.+-]", "", root.get("width", "1600")))
        height = float(viewbox[3]) if len(viewbox) == 4 else float(re.sub(r"[^0-9.+-]", "", root.get("height", "900")))
    except ValueError:
        width, height = 1600.0, 900.0
    overlay_records, overlay_ids = _render_overlays(root, overlays, state, width, height, canvas["font_family"],
                                                    evidence, relative, False)
    parents_before = _parent_map(original)
    ancestors = set()
    for old_id, nodes in _id_occurrences(original).items():
        if old_id in touched:
            for node in nodes:
                parent = parents_before.get(node)
                while parent is not None:
                    if parent.get("id"):
                        ancestors.add(parent.get("id"))
                    parent = parents_before.get(parent)
    structural = {original.get("id")} if original.get("id") else set()
    structural.update(node.get("id") for node in original.iter() if _local(node.tag) == "defs" and node.get("id"))
    preservation = _preservation_report(original, root, touched | overlay_ids, structural, ancestors, resource_ids)
    if preservation["violation_count"]:
        raise RuntimeError("SVG preservation check failed: %s" % canonical_json(preservation["violations"]))
    changes = [{"operation": "source_version", "mode": "edit", "source_file": relative, "source_sha256": source_hash,
                "source_bytes": len(source_bytes), "decision": "Parsed original SVG with ElementTree; edited only declared targets and appended overlays."}]
    changes.extend(resource_records)
    changes.extend(operation_records)
    changes.extend(overlay_records)
    for record in operation_records:
        if record["operation"] == "set_text":
            entry = {"svg_id": record["target"], "type": "text_edit", "reason": record["reason"]}
            if record["eid"]:
                entry.update(_source_entry(record["eid"], evidence))
            else:
                entry.update({"eid": "", "source_file": relative, "locator": record["source"].get("locator", ""), "quote": ""})
            state.content.append(entry)
    layout = {"schema_version": spec["schema_version"], "mode": "edit", "source_mode": "svg",
              "source_file": relative, "source_sha256": source_hash, "preservation": preservation,
              "warnings": state.warnings, "truncated": state.truncated}
    return {"root": root, "state": state, "layout": layout, "changes": changes, "resolved": {}, "source_mode": "svg"}


def _build_edit_raster(spec: Mapping[str, Any], input_dir: str, source: Path, evidence: Mapping[str, Any]) -> Dict[str, Any]:
    if spec["edit"].get("operations"):
        raise ValueError("Raster edit supports overlays only; source pixels cannot receive id-targeted SVG operations")
    overlays = spec["edit"].get("overlays", [])
    if not isinstance(overlays, list):
        raise ValueError("edit.overlays must be an array")
    payload = source.read_bytes()
    source_hash = sha256_bytes(payload)
    width, height, backend = _raster_dimensions(source)
    relative = source.relative_to(Path(input_dir).resolve()).as_posix()
    canvas = _canvas(spec)
    root = ET.Element(_tag("svg"), {"width": _fmt(width), "height": _fmt(height),
                                    "viewBox": "0 0 %d %d" % (width, height), "version": "1.1"})
    layer = _layer(root, "layer-preserved-bitmap", "Preserved original bitmap (not vectorized)")
    image = _el(layer, "image", {"id": "source-bitmap", "x": 0, "y": 0, "width": width, "height": height,
                                 "preserveAspectRatio": "none"})
    mime = "image/png" if source.suffix.casefold() == ".png" else "image/jpeg"
    image.set("href", "data:%s;base64,%s" % (mime, base64.b64encode(payload).decode("ascii")))
    image.set("{%s}href" % XLINK, image.get("href"))
    state = _RenderState()
    # Reserve the fixed base id consistently with other newly rendered ids.
    state.ids.add("source-bitmap")
    records, overlay_ids = _render_overlays(root, overlays, state, float(width), float(height), canvas["font_family"],
                                            evidence, relative, True)
    note = "原始像素保留、仅新增元素可编辑，位图本体非矢量化"
    layout = {"schema_version": spec["schema_version"], "mode": "edit", "source_mode": "raster",
              "source_file": relative, "source_sha256": source_hash, "source_dimensions": {"width": width, "height": height},
              "dimension_backend": backend, "preservation": {"original_bytes_embedded_base64": True,
              "original_pixels_editable": False, "note": note},
              "warnings": state.warnings, "truncated": state.truncated}
    changes = [{"operation": "source_version", "mode": "edit", "source_file": relative, "source_sha256": source_hash,
                "source_bytes": len(payload), "source_width": width, "source_height": height,
                "decision": note}]
    changes.extend(records)
    return {"root": root, "state": state, "layout": layout, "changes": changes, "resolved": {}, "source_mode": "raster"}


def _build_edit(spec: Mapping[str, Any], input_dir: str, evidence: Mapping[str, Any]) -> Dict[str, Any]:
    edit = spec.get("edit")
    if not isinstance(edit, dict):
        raise ValueError("edit mode requires an edit object")
    source_value = _string(edit.get("source_file"), "edit.source_file")
    source = relative_input_path(input_dir, source_value)
    suffix = source.suffix.casefold()
    if suffix == ".svg":
        return _build_edit_svg(spec, input_dir, source, evidence)
    if suffix in (".png", ".jpg", ".jpeg"):
        return _build_edit_raster(spec, input_dir, source, evidence)
    raise ValueError("edit.source_file must explicitly name an SVG, PNG, JPEG, or JPG inside input_dir")


def _serialize(root: ET.Element, preserve_whitespace: bool = False) -> str:
    # Pretty indentation inserts text/tail whitespace throughout an XML tree.
    # That is fine for newly generated graphics but would violate edit-mode
    # subtree preservation, so existing SVG trees are serialized without it.
    if not preserve_whitespace:
        ET.indent(root, space="  ")
    body = ET.tostring(root, encoding="unicode", short_empty_elements=True)
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + body + "\n"


def _validate_content_map(svg_text: str, content: Mapping[str, Any]) -> None:
    try:
        root = ET.fromstring(svg_text)
    except ET.ParseError as exc:
        raise RuntimeError("Generated SVG is not parseable: %s" % exc) from exc
    occurrences = _id_occurrences(root)
    for entry in content["entries"]:
        identifier = entry["svg_id"]
        matches = occurrences.get(identifier, [])
        if len(matches) != 1:
            raise RuntimeError("content_map id %r has %d matches in final SVG" % (identifier, len(matches)))


def build_figure(spec: dict, input_dir: str, work_dir: str) -> dict:
    """Render one deterministic SVG and write all required audit artifacts.

    Raises ValueError/OSError/RuntimeError for invalid schema, data, sources, or
    failed preservation checks; it never fabricates a fallback scientific figure.
    """
    if not isinstance(spec, dict):
        raise ValueError("spec must be a dict")
    if spec.get("schema_version") != "source-bound-ga/3.0":
        raise ValueError("schema_version must be source-bound-ga/3.0")
    mode = spec.get("mode")
    if mode not in ("abstract", "edit"):
        raise ValueError("mode must be abstract or edit")
    input_path = Path(input_dir).expanduser().resolve(strict=True)
    if not input_path.is_dir():
        raise ValueError("input_dir must be a directory")
    evidence = _validate_evidence(spec)
    built = _build_abstract(spec, str(input_path), evidence) if mode == "abstract" else _build_edit(spec, str(input_path), evidence)
    svg_text = _serialize(built["root"], preserve_whitespace=(built["source_mode"] == "svg"))
    state: _RenderState = built["state"]
    layout = built["layout"]
    layout["warnings"] = state.warnings
    layout["truncated"] = state.truncated
    content = {"schema_version": spec["schema_version"], "mode": mode, "entries": state.content}
    _validate_content_map(svg_text, content)
    output_dir = Path(work_dir).expanduser().resolve() / "figure"
    output_dir.mkdir(parents=True, exist_ok=True)
    svg_path = output_dir / "figure.svg"
    write_text(svg_path, svg_text)
    write_json(output_dir / "layout.json", layout)
    write_json(output_dir / "resolved_charts.json", built["resolved"])
    write_json(output_dir / "change_records.json", built["changes"])
    write_json(output_dir / "content_map.json", content)
    return {"svg": str(svg_path), "layout": layout, "warnings": state.warnings,
            "change_records": built["changes"], "content_map": content,
            "truncated": state.truncated, "source_mode": built["source_mode"]}


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Render deterministic source-bound SVG (no PNG/PDF export)")
    parser.add_argument("--spec", required=True, help="Agent-authored source-bound-ga/3.0 JSON spec")
    parser.add_argument("--input", required=True, help="Input/source data directory")
    parser.add_argument("--work", required=True, help="Work directory; figure/ artifacts are written here")
    args = parser.parse_args(argv)
    try:
        spec = read_json(Path(args.spec).expanduser())
        report = build_figure(spec, args.input, args.work)
    except Exception as exc:
        parser.exit(1, "render.py failed: %s: %s\n" % (type(exc).__name__, exc))
    sys.stdout.write(json.dumps({"svg": report["svg"], "source_mode": report["source_mode"],
                                 "warnings": len(report["warnings"]), "truncated": len(report["truncated"])},
                                ensure_ascii=False, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
