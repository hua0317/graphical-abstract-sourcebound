#!/usr/bin/env python3
"""Faithful, vector-first SVG export with auditable raster/PDF validation.

Only the Python standard library is required.  Pillow and PyMuPDF (fitz), when
already installed, add independent image and PDF inspection.  No dependency is
installed by this module.
"""

from __future__ import annotations

import argparse
import datetime as _datetime
import importlib.metadata
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
import xml.etree.ElementTree as ET
import zlib

__all__ = ["export_figure", "main"]

_CSS_DPI = 96.0
_PDF_POINTS_PER_INCH = 72.0
_NUMBER = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
_LENGTH_RE = re.compile(r"^\s*(" + _NUMBER + r")\s*([A-Za-z%]*)\s*$")
_LENGTH_TO_PX = {
    "": 1.0,
    "px": 1.0,
    "in": 96.0,
    "cm": 96.0 / 2.54,
    "mm": 96.0 / 25.4,
    "q": 96.0 / 101.6,
    "pt": 96.0 / 72.0,
    "pc": 16.0,
}


def _utc_now() -> str:
    return _datetime.datetime.now(_datetime.timezone.utc).isoformat()


def _short(value: Any, limit: int = 5000) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    text = str(value)
    return text if len(text) <= limit else text[:limit] + "\n...[truncated]"


def _remaining(deadline: float) -> float:
    return max(0.0, deadline - time.monotonic())


def _run_command(command: Sequence[str], deadline: float) -> subprocess.CompletedProcess:
    remaining = _remaining(deadline)
    if remaining <= 0.0:
        raise TimeoutError("No time remains in the export timeout budget")
    return subprocess.run(
        [str(part) for part in command],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=remaining,
        check=False,
    )


def _tool_version(executable: str, deadline: float) -> str:
    try:
        # Version probes share the same monotonic budget as actual rendering.
        result = _run_command([executable, "--version"], deadline)
        text = (result.stdout or result.stderr or "").strip()
        return _short(text.splitlines()[0] if text else "unknown", 500)
    except Exception:
        return "unknown"


def _cairosvg_version() -> str:
    try:
        return importlib.metadata.version("cairosvg")
    except Exception:
        return "unknown"


def _optional_module_available(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except Exception:
        return False


def _css_length(value: Optional[str]) -> Optional[float]:
    if value is None:
        return None
    match = _LENGTH_RE.match(value)
    if not match:
        return None
    number = float(match.group(1))
    unit = match.group(2).lower()
    if unit not in _LENGTH_TO_PX or not math.isfinite(number) or number <= 0:
        return None
    return number * _LENGTH_TO_PX[unit]


def _parse_viewbox(root: ET.Element) -> Optional[List[float]]:
    raw = root.get("viewBox")
    if not raw:
        return None
    parts = [part for part in re.split(r"[\s,]+", raw.strip()) if part]
    if len(parts) != 4:
        raise ValueError("SVG viewBox must contain exactly four numbers")
    try:
        values = [float(part) for part in parts]
    except ValueError as exc:
        raise ValueError("SVG viewBox contains a non-numeric value") from exc
    if not all(math.isfinite(value) for value in values) or values[2] <= 0 or values[3] <= 0:
        raise ValueError("SVG viewBox width and height must be finite and positive")
    return values


def _svg_geometry(svg_path: Path, dpi: float) -> Dict[str, Any]:
    try:
        root = ET.parse(str(svg_path)).getroot()
    except Exception as exc:
        raise ValueError("Cannot parse SVG XML: %s" % exc) from exc
    if root.tag.rsplit("}", 1)[-1].lower() != "svg":
        raise ValueError("The XML document root is not an SVG element")

    width_raw = root.get("width")
    height_raw = root.get("height")
    viewbox = _parse_viewbox(root)
    width_px = _css_length(width_raw)
    height_px = _css_length(height_raw)
    notes: List[str] = []

    if width_raw is not None and width_px is None:
        notes.append("SVG width %r is not an absolute CSS length; viewBox/other dimension fallback was used." % width_raw)
    if height_raw is not None and height_px is None:
        notes.append("SVG height %r is not an absolute CSS length; viewBox/other dimension fallback was used." % height_raw)

    ratio: Optional[float] = None
    if width_px is not None and height_px is not None:
        ratio = width_px / height_px
    elif viewbox is not None:
        ratio = viewbox[2] / viewbox[3]

    if width_px is not None and height_px is not None:
        css_width, css_height = width_px, height_px
        size_source = "width/height"
    elif width_px is not None and ratio is not None:
        css_width, css_height = width_px, width_px / ratio
        size_source = "width + viewBox aspect ratio"
    elif height_px is not None and ratio is not None:
        css_height, css_width = height_px, height_px * ratio
        size_source = "height + viewBox aspect ratio"
    elif viewbox is not None:
        css_width, css_height = viewbox[2], viewbox[3]
        size_source = "viewBox"
        notes.append("Absolute SVG width/height were unavailable; viewBox user units were treated as CSS pixels.")
    else:
        raise ValueError("Cannot determine SVG dimensions from width/height/viewBox")

    if not (math.isfinite(css_width) and math.isfinite(css_height) and css_width > 0 and css_height > 0):
        raise ValueError("Computed SVG dimensions are not finite and positive")
    target_width = max(1, int(round(css_width * dpi / _CSS_DPI)))
    target_height = max(1, int(round(css_height * dpi / _CSS_DPI)))
    return {
        "source_width": width_raw,
        "source_height": height_raw,
        "viewBox": viewbox,
        "css_width": css_width,
        "css_height": css_height,
        "size_source": size_source,
        "width": target_width,
        "height": target_height,
        "geometry_notes": notes,
    }


def _png_header(path: Path) -> Dict[str, Any]:
    with path.open("rb") as handle:
        header = handle.read(33)
    if len(header) < 24 or header[:8] != b"\x89PNG\r\n\x1a\n" or header[12:16] != b"IHDR":
        raise ValueError("Output does not have a valid PNG signature/IHDR")
    width, height = struct.unpack(">II", header[16:24])
    if width < 1 or height < 1:
        raise ValueError("PNG has zero width or height")
    return {"width": width, "height": height}


def _basic_output_check(path: Path, fmt: str, target: Dict[str, Any]) -> None:
    if not path.is_file() or path.stat().st_size <= 0:
        raise ValueError("Renderer did not create a non-empty output file")
    if fmt == "png":
        dimensions = _png_header(path)
        if dimensions["width"] != target["width"] or dimensions["height"] != target["height"]:
            raise ValueError(
                "PNG dimensions %sx%s do not match target %sx%s"
                % (dimensions["width"], dimensions["height"], target["width"], target["height"])
            )
    else:
        with path.open("rb") as handle:
            if handle.read(5) != b"%PDF-":
                raise ValueError("Output does not have a PDF file header")


def _pdf_header(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            return handle.read(5) == b"%PDF-"
    except OSError:
        return False


def _browser_candidates() -> List[Dict[str, str]]:
    """Return installed browsers in Chromium, Chrome, Edge order."""
    specifications: List[Tuple[str, str, List[str]]] = []
    if os.name == "nt":
        program_files = [os.environ.get(name, "") for name in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")]
        roots = [Path(item) for item in program_files if item]
        specifications.extend(
            [
                ("chromium", "chromium.exe", [str(root / "Chromium" / "Application" / "chrome.exe") for root in roots]),
                ("chrome", "chrome.exe", [str(root / "Google" / "Chrome" / "Application" / "chrome.exe") for root in roots]),
                ("edge", "msedge.exe", [str(root / "Microsoft" / "Edge" / "Application" / "msedge.exe") for root in roots]),
            ]
        )
    else:
        specifications.extend(
            [
                ("chromium", "chromium", []),
                ("chromium", "chromium-browser", []),
                ("chrome", "google-chrome", []),
                ("chrome", "google-chrome-stable", []),
                ("edge", "microsoft-edge", []),
                ("edge", "microsoft-edge-stable", []),
            ]
        )
    candidates: List[Dict[str, str]] = []
    seen = set()
    for backend, command, windows_paths in specifications:
        possibilities = [shutil.which(command)] + windows_paths
        for possibility in possibilities:
            if possibility and os.path.isfile(possibility):
                resolved = str(Path(possibility).resolve())
                key = os.path.normcase(resolved)
                if key not in seen:
                    seen.add(key)
                    candidates.append({"backend": backend, "executable": resolved})
                    break
    return candidates


def _inline_svg(svg_path: Path) -> str:
    text = svg_path.read_text(encoding="utf-8-sig")
    # An XML declaration is not valid inside an HTML body; SVG markup itself is
    # embedded unchanged (no redraw, path conversion, or simplification).
    return re.sub(r"^\s*<\?xml[^>]*\?>\s*", "", text, count=1, flags=re.IGNORECASE)


def _browser_command(
    fmt: str,
    executable: str,
    svg_path: Path,
    output_path: Path,
    target: Dict[str, Any],
    dpi: float,
    temp_root: Path,
) -> List[str]:
    css_width = target["css_width"]
    css_height = target["css_height"]
    html = """<!doctype html>
<html><head><meta charset="utf-8"><style>
@page { size: %(width).12fpx %(height).12fpx; margin: 0; }
html, body { margin: 0 !important; padding: 0 !important; border: 0 !important;
  width: %(width).12fpx; height: %(height).12fpx; overflow: hidden; }
svg { display: block; margin: 0 !important; width: %(width).12fpx !important;
  height: %(height).12fpx !important; }
</style></head><body>%(svg)s</body></html>
""" % {"width": css_width, "height": css_height, "svg": _inline_svg(svg_path)}
    html_path = temp_root / "figure.html"
    html_path.write_text(html, encoding="utf-8")
    profile = temp_root / "profile"
    profile.mkdir()
    command = [
        executable,
        "--headless",
        "--disable-gpu",
        "--disable-extensions",
        "--disable-background-networking",
        "--hide-scrollbars",
        "--allow-file-access-from-files",
        "--user-data-dir=" + str(profile),
        "--no-first-run",
    ]
    if os.name != "nt":
        command.append("--no-sandbox")
    if fmt == "png":
        scale = dpi / _CSS_DPI
        window_width = max(1, int(round(css_width)))
        window_height = max(1, int(round(css_height)))
        command.extend(
            [
                "--force-device-scale-factor=" + format(scale, ".12g"),
                "--window-size=%d,%d" % (window_width, window_height),
                "--screenshot=" + str(output_path),
            ]
        )
    else:
        command.extend(
            [
                "--print-to-pdf=" + str(output_path),
                "--print-to-pdf-no-header",
                "--no-pdf-header-footer",
            ]
        )
    command.append(html_path.as_uri())
    return command


def _pymupdf_incompatibilities(svg_path: Path) -> List[str]:
    """Identify SVG semantics that MuPDF is known to drop silently.

    Newly generated dashed segments carry data-explicit-dash=true: their visible
    geometry is already segmented, so the attribute is documentary rather than
    a rendering dependency.  Original/externally edited markers and dashes must
    instead use a faithful backend or fail honestly.
    """
    findings: List[str] = []
    try:
        root = ET.parse(str(svg_path)).getroot()
    except Exception as exc:
        return ["SVG compatibility parse failed: %s" % exc]
    for element in root.iter():
        identifier = element.get("id", "<no-id>")
        for raw_name, value in element.attrib.items():
            name = raw_name.rsplit("}", 1)[-1]
            if name in ("marker", "marker-start", "marker-mid", "marker-end") and value.strip():
                findings.append("marker on %s" % identifier)
            if name == "stroke-dasharray" and value.strip().lower() not in ("", "none") and element.get("data-explicit-dash") != "true":
                findings.append("non-explicit stroke-dasharray on %s" % identifier)
        style = element.get("style", "")
        if re.search(r"(?:^|;)\s*marker(?:-start|-mid|-end)?\s*:", style):
            findings.append("CSS marker on %s" % identifier)
        dash = re.search(r"(?:^|;)\s*stroke-dasharray\s*:\s*([^;]+)", style)
        if dash and dash.group(1).strip().lower() not in ("", "none") and element.get("data-explicit-dash") != "true":
            findings.append("non-explicit CSS stroke-dasharray on %s" % identifier)
    return sorted(set(findings))


def _export_with_backends(
    fmt: str,
    svg_path: Path,
    output_path: Path,
    target: Dict[str, Any],
    dpi: float,
    deadline: float,
) -> Tuple[Optional[str], List[Dict[str, Any]], Optional[str]]:
    attempts: List[Dict[str, Any]] = []
    selected: Optional[str] = None
    last_error: Optional[str] = None

    def run_attempt(backend: str, executable: Optional[str], command: Optional[List[str]], version: Optional[str] = None) -> bool:
        nonlocal selected, last_error
        attempt: Dict[str, Any] = {
            "backend": backend,
            "version": version,
            "command": command,
            "success": False,
            "error": None,
        }
        attempts.append(attempt)
        started = time.monotonic()
        try:
            if not executable or command is None:
                raise RuntimeError("Backend is not installed or no executable was found")
            if version is None:
                attempt["version"] = _tool_version(executable, deadline)
            if output_path.exists():
                output_path.unlink()
            result = _run_command(command, deadline)
            attempt["returncode"] = result.returncode
            attempt["stdout"] = _short(result.stdout)
            attempt["stderr"] = _short(result.stderr)
            if result.returncode != 0:
                raise RuntimeError("Renderer exited with return code %s" % result.returncode)
            _basic_output_check(output_path, fmt, target)
            attempt["success"] = True
            selected = backend
            return True
        except subprocess.TimeoutExpired as exc:
            last_error = "Renderer timed out after %.3f seconds" % float(exc.timeout)
            attempt["error"] = last_error
        except Exception as exc:
            last_error = "%s: %s" % (type(exc).__name__, exc)
            attempt["error"] = last_error
        finally:
            attempt["duration_seconds"] = round(time.monotonic() - started, 6)
        if output_path.exists():
            try:
                output_path.unlink()
            except OSError:
                pass
        return False

    # 1. Python CairoSVG.  A child interpreter makes the shared timeout real.
    cairo_png_code = (
        "import cairosvg,sys;"
        "cairosvg.svg2png(url=sys.argv[1],write_to=sys.argv[2],"
        "output_width=int(sys.argv[3]),output_height=int(sys.argv[4]))"
    )
    cairo_pdf_code = "import cairosvg,sys;cairosvg.svg2pdf(url=sys.argv[1],write_to=sys.argv[2])"
    if _optional_module_available("cairosvg"):
        if fmt == "png":
            cairo_command = [
                sys.executable,
                "-c",
                cairo_png_code,
                str(svg_path),
                str(output_path),
                str(target["width"]),
                str(target["height"]),
            ]
        else:
            # svg2pdf writes a PDF surface directly; SVG vectors are not first
            # rasterized or replaced with a screenshot.
            cairo_command = [sys.executable, "-c", cairo_pdf_code, str(svg_path), str(output_path)]
        if run_attempt("cairosvg", sys.executable, cairo_command, _cairosvg_version()):
            return selected, attempts, None
    else:
        run_attempt("cairosvg", None, None, None)

    # 2. librsvg.
    rsvg = shutil.which("rsvg-convert")
    if rsvg:
        rsvg_command = [rsvg, "--format", fmt, "--output", str(output_path)]
        if fmt == "png":
            rsvg_command.extend(["--width", str(target["width"]), "--height", str(target["height"])])
        rsvg_command.append(str(svg_path))
        if run_attempt("rsvg-convert", rsvg, rsvg_command):
            return selected, attempts, None
    else:
        run_attempt("rsvg-convert", None, None)

    # 3. Inkscape.  Both export dimensions are explicit for PNG; PDF stays vector.
    inkscape = shutil.which("inkscape")
    if inkscape:
        inkscape_command = [
            inkscape,
            str(svg_path),
            "--export-type=" + fmt,
            "--export-filename=" + str(output_path),
        ]
        if fmt == "png":
            inkscape_command.extend(
                ["--export-width=" + str(target["width"]), "--export-height=" + str(target["height"])]
            )
        if run_attempt("inkscape", inkscape, inkscape_command):
            return selected, attempts, None
    else:
        run_attempt("inkscape", None, None)

    # 4. PyMuPDF/MuPDF: parse the actual SVG document, preserving vectors in PDF.
    # A child interpreter keeps this backend within the shared wall-clock budget.
    mupdf_incompatibilities = _pymupdf_incompatibilities(svg_path)
    if mupdf_incompatibilities:
        last_error = "PyMuPDF skipped because this SVG requires semantics it can drop silently: " + "; ".join(mupdf_incompatibilities)
        attempts.append({
            "backend": "pymupdf", "version": None, "command": None,
            "success": False, "error": last_error, "duration_seconds": 0.0,
            "compatibility_skip": True,
        })
    elif _optional_module_available("fitz") or _optional_module_available("pymupdf"):
        mupdf_common = (
            "import importlib,importlib.util,sys;"
            "f=importlib.import_module('fitz') if importlib.util.find_spec('fitz') else importlib.import_module('pymupdf');"
            "d=f.open(sys.argv[1]);p=d[0];"
        )
        if fmt == "png":
            mupdf_code = mupdf_common + (
                "m=f.Matrix(int(sys.argv[3])/p.rect.width,int(sys.argv[4])/p.rect.height);"
                "x=p.get_pixmap(matrix=m,alpha=False);x.set_dpi(int(float(sys.argv[5])),int(float(sys.argv[5])));"
                "x.save(sys.argv[2])"
            )
            mupdf_command = [sys.executable, "-c", mupdf_code, str(svg_path), str(output_path), str(target["width"]), str(target["height"]), str(dpi)]
        else:
            # MuPDF interprets an SVG user unit as a point when opening directly.
            # Place the converted vector page on the SVG's true CSS physical size
            # (96 CSS px/inch -> 72 PDF pt/inch) to avoid a 4/3 page-size error.
            mupdf_code = mupdf_common + (
                "src=f.open('pdf',d.convert_to_pdf());out=f.open();"
                "q=out.new_page(width=float(sys.argv[3]),height=float(sys.argv[4]));"
                "q.show_pdf_page(q.rect,src,0);out.save(sys.argv[2])"
            )
            mupdf_command = [
                sys.executable, "-c", mupdf_code, str(svg_path), str(output_path),
                str(target["css_width"] * _PDF_POINTS_PER_INCH / _CSS_DPI),
                str(target["css_height"] * _PDF_POINTS_PER_INCH / _CSS_DPI),
            ]
        try:
            mupdf_version = importlib.metadata.version("pymupdf")
        except Exception:
            mupdf_version = "unknown"
        if run_attempt("pymupdf", sys.executable, mupdf_command, mupdf_version):
            return selected, attempts, None
    else:
        run_attempt("pymupdf", None, None, None)

    # 5. Installed Chromium/Chrome/Edge executables.
    browsers = _browser_candidates()
    if not browsers:
        run_attempt("chromium/chrome/edge", None, None)
    for browser in browsers:
        temp_name = tempfile.mkdtemp(prefix="svg-browser-export-")
        try:
            command = _browser_command(
                fmt,
                browser["executable"],
                svg_path,
                output_path,
                target,
                dpi,
                Path(temp_name),
            )
            if run_attempt(browser["backend"], browser["executable"], command):
                return selected, attempts, None
        except Exception as exc:
            last_error = "Browser setup failed: %s" % exc
            attempts.append(
                {
                    "backend": browser["backend"],
                    "version": None,
                    "command": None,
                    "success": False,
                    "error": last_error,
                }
            )
        finally:
            shutil.rmtree(temp_name, ignore_errors=True)
        if _remaining(deadline) <= 0:
            break
    return selected, attempts, last_error


def _dpi_pair(values: Any) -> Optional[List[float]]:
    if not values:
        return None
    try:
        pair = [float(values[0]), float(values[1])]
        return pair if all(math.isfinite(value) and value > 0 for value in pair) else None
    except Exception:
        return None


def _composite_rgb(image: Any, Image: Any) -> Any:
    rgba = image.convert("RGBA")
    white = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
    return Image.alpha_composite(white, rgba).convert("RGB")


def _nonwhite_ratio_pillow(image: Any, Image: Any) -> float:
    rgb = _composite_rgb(image, Image)
    count = 0
    total = image.size[0] * image.size[1]
    for red, green, blue in rgb.getdata():
        if red < 255 or green < 255 or blue < 255:
            count += 1
    return float(count) / float(total) if total else 0.0


def _paeth(a: int, b: int, c: int) -> int:
    estimate = a + b - c
    da, db, dc = abs(estimate - a), abs(estimate - b), abs(estimate - c)
    return a if da <= db and da <= dc else (b if db <= dc else c)


def _stdlib_png_inspect(path: Path) -> Dict[str, Any]:
    """Inspect PNG and, for common non-interlaced 8-bit forms, count nonwhite.

    This deliberately reports an unavailable ratio rather than treating IDAT
    entropy or compressed byte count as evidence that an image is non-blank.
    """
    data = path.read_bytes()
    if len(data) < 33 or data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("Invalid PNG signature")
    offset = 8
    ihdr = None
    idat = bytearray()
    palette = None
    transparency = None
    dpi = None
    while offset + 12 <= len(data):
        length = struct.unpack(">I", data[offset : offset + 4])[0]
        kind = data[offset + 4 : offset + 8]
        payload = data[offset + 8 : offset + 8 + length]
        if len(payload) != length:
            raise ValueError("Truncated PNG chunk")
        offset += length + 12
        if kind == b"IHDR":
            ihdr = payload
        elif kind == b"PLTE":
            palette = payload
        elif kind == b"tRNS":
            transparency = payload
        elif kind == b"IDAT":
            idat.extend(payload)
        elif kind == b"pHYs" and length == 9:
            x_ppu, y_ppu, unit = struct.unpack(">IIB", payload)
            if unit == 1 and x_ppu and y_ppu:
                dpi = [x_ppu * 0.0254, y_ppu * 0.0254]
        elif kind == b"IEND":
            break
    if ihdr is None or len(ihdr) != 13:
        raise ValueError("Missing PNG IHDR")
    width, height, depth, color_type, compression, filtering, interlace = struct.unpack(">IIBBBBB", ihdr)
    result: Dict[str, Any] = {
        "width": width,
        "height": height,
        "dpi": dpi,
        "nonwhite_ratio": None,
        "nonwhite_definition": "RGB channels composited over white; any channel < 255",
        "validation_backend": "standard-library PNG parser (Pillow unavailable)",
    }
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
    if (
        depth != 8
        or color_type not in channels
        or compression != 0
        or filtering != 0
        or interlace != 0
        or (color_type == 3 and not palette)
    ):
        result["nonwhite_check"] = "unavailable for this PNG encoding"
        return result
    bytes_per_pixel = channels[color_type]
    row_bytes = width * bytes_per_pixel
    raw = zlib.decompress(bytes(idat))
    expected = height * (row_bytes + 1)
    if len(raw) != expected:
        result["nonwhite_check"] = "unavailable: unexpected decompressed data length"
        return result
    previous = bytearray(row_bytes)
    nonwhite = 0
    cursor = 0
    for _row in range(height):
        filter_type = raw[cursor]
        cursor += 1
        row = bytearray(raw[cursor : cursor + row_bytes])
        cursor += row_bytes
        if filter_type not in (0, 1, 2, 3, 4):
            result["nonwhite_check"] = "unavailable: unknown PNG row filter"
            return result
        for index in range(row_bytes):
            left = row[index - bytes_per_pixel] if index >= bytes_per_pixel else 0
            above = previous[index]
            upper_left = previous[index - bytes_per_pixel] if index >= bytes_per_pixel else 0
            if filter_type == 1:
                predictor = left
            elif filter_type == 2:
                predictor = above
            elif filter_type == 3:
                predictor = (left + above) // 2
            elif filter_type == 4:
                predictor = _paeth(left, above, upper_left)
            else:
                predictor = 0
            row[index] = (row[index] + predictor) & 255
        for x in range(width):
            pixel = row[x * bytes_per_pixel : (x + 1) * bytes_per_pixel]
            alpha = 255
            if color_type == 0:
                red = green = blue = pixel[0]
            elif color_type == 2:
                red, green, blue = pixel
            elif color_type == 3:
                palette_index = pixel[0]
                base = palette_index * 3
                if base + 2 >= len(palette):
                    raise ValueError("PNG palette index is out of range")
                red, green, blue = palette[base : base + 3]
                if transparency is not None and palette_index < len(transparency):
                    alpha = transparency[palette_index]
            elif color_type == 4:
                red = green = blue = pixel[0]
                alpha = pixel[1]
            else:
                red, green, blue, alpha = pixel
            if alpha != 255:
                red = (red * alpha + 255 * (255 - alpha) + 127) // 255
                green = (green * alpha + 255 * (255 - alpha) + 127) // 255
                blue = (blue * alpha + 255 * (255 - alpha) + 127) // 255
            if red < 255 or green < 255 or blue < 255:
                nonwhite += 1
        previous = row
    result["nonwhite_ratio"] = nonwhite / float(width * height)
    result["nonwhite_check"] = "complete (non-interlaced 8-bit PNG)"
    return result


def _inspect_png(path: Path, target: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str], List[str]]:
    actual: Dict[str, Any] = {}
    errors: List[str] = []
    limitations: List[str] = []
    dimensions = _png_header(path)
    if dimensions["width"] != target["width"] or dimensions["height"] != target["height"]:
        errors.append("Actual PNG dimensions differ from target_pixels")
    try:
        from PIL import Image  # type: ignore

        with Image.open(str(path)) as image:
            image.load()
            dpi = _dpi_pair(image.info.get("dpi"))
            nonwhite = _nonwhite_ratio_pillow(image, Image)
            actual.update(
                {
                    "width": image.size[0],
                    "height": image.size[1],
                    "dpi": dpi,
                    "dpi_metadata_source": "Pillow image.info",
                    "nonwhite_ratio": nonwhite,
                    "nonwhite_definition": "RGBA composited over white; any RGB channel < 255",
                    "mode": image.mode,
                    "validation_backend": "Pillow",
                }
            )
        if actual["width"] != target["width"] or actual["height"] != target["height"]:
            errors.append("Pillow measured dimensions differ from target_pixels")
        if dpi is None:
            limitations.append("PNG contains no readable DPI metadata; requested DPI was not copied into actual.dpi.")
        if nonwhite == 0.0:
            errors.append("PNG appears blank: measured nonwhite pixel ratio is zero")
    except ImportError:
        actual = _stdlib_png_inspect(path)
        limitations.append(
            "Pillow is unavailable; dimensions come from PNG IHDR, and non-blank/DPI checks use the best-effort standard-library parser."
        )
        if actual.get("nonwhite_ratio") is None:
            limitations.append("Nonwhite pixel ratio could not be measured for this PNG without Pillow; it is reported as null, not guessed.")
        elif actual["nonwhite_ratio"] == 0.0:
            errors.append("PNG appears blank: standard-library measured nonwhite pixel ratio is zero")
        if actual.get("dpi") is None:
            limitations.append("PNG DPI metadata is unavailable; requested DPI was not treated as actual metadata.")
    except Exception as exc:
        errors.append("PNG inspection failed: %s: %s" % (type(exc).__name__, exc))
    actual["file_size_bytes"] = path.stat().st_size if path.exists() else 0
    return actual, errors, limitations


def _fitz_version(fitz: Any) -> str:
    for attribute in ("VersionBind", "__version__"):
        value = getattr(fitz, attribute, None)
        if value:
            return str(value)
    return "unknown"


def _inspect_pdf(
    path: Path,
    outdir: Path,
    target: Dict[str, Any],
    dpi: float,
) -> Tuple[Dict[str, Any], List[str], List[str]]:
    actual: Dict[str, Any] = {
        "valid_header": _pdf_header(path),
        "file_size_bytes": path.stat().st_size if path.exists() else 0,
        "page_count": None,
        "page_size_points": None,
        "expected_page_size_points": [
            target["css_width"] * _PDF_POINTS_PER_INCH / _CSS_DPI,
            target["css_height"] * _PDF_POINTS_PER_INCH / _CSS_DPI,
        ],
        "page_size_matches": None,
        "text_length": None,
    }
    errors: List[str] = []
    limitations: List[str] = []
    if not actual["valid_header"]:
        errors.append("PDF header is invalid")
        return actual, errors, limitations
    try:
        import fitz  # type: ignore

        actual["validator"] = "PyMuPDF " + _fitz_version(fitz)
        document = fitz.open(str(path))
        try:
            actual["page_count"] = document.page_count
            if document.page_count != 1:
                errors.append("PDF must contain exactly one page; measured %s" % document.page_count)
                return actual, errors, limitations
            page = document.load_page(0)
            width = float(page.rect.width)
            height = float(page.rect.height)
            actual["page_size_points"] = [width, height]
            expected = actual["expected_page_size_points"]
            tolerance_w = max(1.5, abs(expected[0]) * 0.02)
            tolerance_h = max(1.5, abs(expected[1]) * 0.02)
            matches = abs(width - expected[0]) <= tolerance_w and abs(height - expected[1]) <= tolerance_h
            actual["page_size_matches"] = matches
            actual["page_size_tolerance_points"] = [tolerance_w, tolerance_h]
            if not matches:
                errors.append("PDF page size differs from the SVG's CSS physical size beyond tolerance")
            actual["text_length"] = len(page.get_text() or "")
            preview_path = outdir / "preview_pdf.png"
            scale = dpi / _PDF_POINTS_PER_INCH
            pixmap = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
            pixmap.save(str(preview_path))
            preview_dimensions = _png_header(preview_path)
            actual["preview"] = {
                "path": str(preview_path),
                "width": preview_dimensions["width"],
                "height": preview_dimensions["height"],
                "renderer": "PyMuPDF page.get_pixmap",
                "valid_png_header": True,
            }
        finally:
            document.close()
    except ImportError:
        limitations.append(
            "PyMuPDF (fitz) is unavailable; PDF page count, page size, text length, and preview_pdf.png could not be validated/generated."
        )
    except Exception as exc:
        errors.append("PDF inspection/preview failed: %s: %s" % (type(exc).__name__, exc))
    return actual, errors, limitations


def _pdffonts_check(path: Path, deadline: float) -> Dict[str, Any]:
    executable = shutil.which("pdffonts")
    if not executable:
        return {"status": "unavailable", "tool": "pdffonts", "detail": "pdffonts was not found on PATH"}
    command = [executable, str(path)]
    result: Dict[str, Any] = {"status": "available", "tool": "pdffonts", "command": command}
    try:
        completed = _run_command(command, deadline)
        result.update(
            {
                "returncode": completed.returncode,
                "stdout": _short(completed.stdout),
                "stderr": _short(completed.stderr),
                "fonts": [],
                "all_embedded": None,
            }
        )
        fonts = []
        for line in (completed.stdout or "").splitlines():
            match = re.search(r"\s+(yes|no)\s+(yes|no)\s+(yes|no)\s+\d+\s+\d+\s*$", line, re.IGNORECASE)
            if match:
                fonts.append({"embedded": match.group(1).lower() == "yes", "row": line.strip()})
        result["fonts"] = fonts
        result["font_count"] = len(fonts)
        if fonts:
            result["all_embedded"] = all(font["embedded"] for font in fonts)
        if completed.returncode != 0:
            result["status"] = "error"
    except Exception as exc:
        result.update({"status": "error", "error": "%s: %s" % (type(exc).__name__, exc)})
    return result


def _write_gray(source: Path, outdir: Path) -> Tuple[Optional[str], Optional[str]]:
    try:
        from PIL import Image  # type: ignore
    except ImportError:
        return None, "Pillow is unavailable; figure_gray.png was not generated."
    try:
        gray_path = outdir / "figure_gray.png"
        with Image.open(str(source)) as image:
            _composite_rgb(image, Image).convert("L").save(str(gray_path), format="PNG")
        return str(gray_path), None
    except Exception as exc:
        return None, "Could not generate figure_gray.png: %s: %s" % (type(exc).__name__, exc)


def _normalise_formats(formats: Iterable[str]) -> List[str]:
    result: List[str] = []
    for item in formats:
        for value in str(item).split(","):
            value = value.strip().lower()
            if not value:
                continue
            if value not in ("png", "pdf"):
                raise ValueError("Unsupported format %r; choose png and/or pdf" % value)
            if value not in result:
                result.append(value)
    if not result:
        raise ValueError("At least one output format is required")
    return result


def export_figure(
    svg_path: Any,
    outdir: Any,
    dpi: float = 300,
    formats: Iterable[str] = ("png", "pdf"),
    timeout: float = 120,
) -> Dict[str, Any]:
    """Export one SVG and return (and persist) an audit report.

    Rendering or validation failure is represented in the returned report rather
    than raised.  The CLI maps any requested-format failure to exit status 2.
    """
    started = time.monotonic()
    svg = Path(svg_path).expanduser().resolve()
    output_dir = Path(outdir).expanduser().resolve()
    report_path = output_dir / "export_report.json"
    report: Dict[str, Any] = {
        "svg_path": str(svg),
        "outdir": str(output_dir),
        "report_path": str(report_path),
        "started_at": _utc_now(),
        "requested_dpi": dpi,
        "requested_formats": [],
        "target_pixels": None,
        "backend": {},
        "formats": {},
        "font_check": {"status": "not_requested"},
        "figure_gray": None,
        "limitations": [],
        "success": False,
    }

    def limitation(text: str) -> None:
        if text not in report["limitations"]:
            report["limitations"].append(text)

    try:
        dpi_value = float(dpi)
        timeout_value = float(timeout)
        if not math.isfinite(dpi_value) or dpi_value <= 0:
            raise ValueError("dpi must be finite and positive")
        if not math.isfinite(timeout_value) or timeout_value <= 0:
            raise ValueError("timeout must be finite and positive")
        report["requested_dpi"] = dpi_value
        report["requested_timeout_seconds"] = timeout_value
        requested_formats = _normalise_formats(formats)
        report["requested_formats"] = requested_formats
        output_dir.mkdir(parents=True, exist_ok=True)
        deadline = started + timeout_value
        target = _svg_geometry(svg, dpi_value)
        report["target_pixels"] = target
        for note in target["geometry_notes"]:
            limitation(note)
        stem = svg.stem

        for fmt in requested_formats:
            output_path = output_dir / (stem + "." + fmt)
            format_report: Dict[str, Any] = {
                "output": str(output_path),
                "backend": None,
                "attempts": [],
                "success": False,
                "error": None,
                "actual": {},
            }
            report["formats"][fmt] = format_report
            report["backend"][fmt] = None
            if _remaining(deadline) <= 0:
                format_report["error"] = "Timeout budget exhausted before this format was attempted"
                continue
            try:
                backend, attempts, render_error = _export_with_backends(
                    fmt, svg, output_path, target, dpi_value, deadline
                )
                format_report["attempts"] = attempts
                format_report["backend"] = backend
                report["backend"][fmt] = backend
                validation_errors: List[str] = []
                if backend is None:
                    validation_errors.append(render_error or "All rendering backends failed or were unavailable")
                elif fmt == "png":
                    actual, validation_errors, notes = _inspect_png(output_path, target)
                    format_report["actual"] = actual
                    for note in notes:
                        limitation(note)
                else:
                    actual, validation_errors, notes = _inspect_pdf(output_path, output_dir, target, dpi_value)
                    format_report["actual"] = actual
                    for note in notes:
                        limitation(note)
                    format_report["font_check"] = _pdffonts_check(output_path, deadline)
                    report["font_check"] = format_report["font_check"]
                if validation_errors:
                    format_report["error"] = "; ".join(validation_errors)
                else:
                    format_report["success"] = True
            except Exception as exc:
                format_report["error"] = "%s: %s" % (type(exc).__name__, exc)

        # Prefer the full-resolution exported PNG; PDF-only exports use the real
        # PyMuPDF preview when available.  A grayscale file is never fabricated.
        gray_source: Optional[Path] = None
        png_report = report["formats"].get("png")
        if png_report and png_report.get("success"):
            gray_source = output_dir / (stem + ".png")
        elif (output_dir / "preview_pdf.png").is_file():
            gray_source = output_dir / "preview_pdf.png"
        if gray_source is not None:
            gray_path, gray_note = _write_gray(gray_source, output_dir)
            report["figure_gray"] = gray_path
            if gray_note:
                limitation(gray_note)
        elif _optional_module_available("PIL"):
            limitation("No validated PNG/PDF preview was available for figure_gray.png generation.")

        report["success"] = bool(requested_formats) and all(
            report["formats"].get(fmt, {}).get("success", False) for fmt in requested_formats
        )
    except Exception as exc:
        report["fatal_error"] = "%s: %s" % (type(exc).__name__, exc)
        report["success"] = False

    report["elapsed_seconds"] = round(time.monotonic() - started, 6)
    report["finished_at"] = _utc_now()
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        report["report_written"] = True
    except Exception as exc:
        report["report_written"] = False
        report["report_write_error"] = "%s: %s" % (type(exc).__name__, exc)
    return report


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Faithfully export SVG to PNG/PDF and write export_report.json")
    parser.add_argument("--svg", required=True, help="Input SVG file")
    parser.add_argument("--outdir", required=True, help="Output directory")
    parser.add_argument("--dpi", type=float, default=300, help="Requested PNG DPI (CSS SVG uses 96 DPI)")
    parser.add_argument(
        "--formats",
        nargs="+",
        default=["png", "pdf"],
        help="Formats: png pdf (comma-separated values are also accepted)",
    )
    parser.add_argument("--timeout", type=float, default=120, help="Shared export/validation timeout in seconds")
    args = parser.parse_args(argv)
    report = export_figure(args.svg, args.outdir, dpi=args.dpi, formats=args.formats, timeout=args.timeout)
    return 0 if report.get("success") else 2


if __name__ == "__main__":
    raise SystemExit(main())
