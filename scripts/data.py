"""Standard-library data binding for graphical-abstract charts.

The public API is :func:`load_table`, :func:`profile_table`,
:func:`resolve_chart`, and :func:`resolution_digest`.

``load_table`` reads UTF-8/UTF-8-BOM CSV, TSV, and JSON. JSON input is either a
list of objects or an object containing exactly one ``data``/``records`` array.
Every returned row contains a reserved ``_source`` object: CSV records have a
one-based physical ``line`` (header 1, first ordinary data record 2), while JSON
records have a JSON ``path`` such as ``$.data[3]``. JSON columns are the union
of keys in *all* records, not merely keys in the first record. Empty cells are
``None``. A column is converted to numbers only when every non-missing value is
numeric; numeric conversion and all loaded JSON numbers reject non-finite
values. Input cells must be scalar, and the reserved column name ``_source`` is
not accepted in source data.

``profile_table`` examines every row, not just its sample. It reports inferred
column types, missing/unique counts, numeric extrema, full-row duplicates, and
single-/two-column duplicate-key candidates. Unique counts can be capped. These
candidates describe repetition; they do not infer an experimental design.

``resolve_chart`` consumes ``chart['data']`` with ``file``, ``x_column``, and
``y_column`` plus the optional fields documented in its docstring. Filtering is
exact and type-aware. Unordered categories and groups retain first-appearance
order after filtering. ``category_order`` overrides that order; omitted observed
categories are appended in first-appearance order. Aggregation is never guessed.
Source error columns are valid only with ``aggregation='none'``. Missing units
remain ``''``; labels and units are never inferred from data.

All paths used for chart data are resolved and must remain inside ``input_dir``.
JSON emitted by the CLI is UTF-8, ``ensure_ascii=False``, ``indent=2``, sorted by
object key, and rejects NaN/Infinity. ``resolution_digest`` hashes the canonical
compact UTF-8 JSON representation of the complete resolution with SHA256.

CLI examples::

    python data.py profile --input measurements.csv --out profile.json
    python data.py resolve --spec spec.json --panel-id p1 --input ./data --out binding.json

No third-party packages are required.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import itertools
import json
import math
import re
import statistics
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Sequence, Tuple

__all__ = [
    "load_table",
    "profile_table",
    "resolve_chart",
    "resolution_digest",
    "main",
]

_SOURCE = "_source"
_NUMBER_RE = re.compile(
    r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$"
)
_INTEGER_RE = re.compile(r"^[+-]?\d+$")
_NONFINITE_RE = re.compile(r"^[+-]?(?:nan|inf(?:inity)?)$", re.IGNORECASE)


def _reject_json_constant(token: str) -> None:
    raise ValueError("JSON contains non-finite number {!r}".format(token))


def _object_without_duplicate_keys(pairs: Sequence[Tuple[str, Any]]) -> Dict[str, Any]:
    result: Dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("JSON object contains duplicate key {!r}".format(key))
        result[key] = value
    return result


def _read_json_document(path: Path) -> Any:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("{} must be valid UTF-8: {}".format(path, exc)) from exc
    try:
        return json.loads(
            text,
            parse_constant=_reject_json_constant,
            object_pairs_hook=_object_without_duplicate_keys,
        )
    except json.JSONDecodeError as exc:
        raise ValueError(
            "Invalid JSON in {} at line {}, column {}: {}".format(
                path, exc.lineno, exc.colno, exc.msg
            )
        ) from exc


def _finite_number(value: Any, location: str) -> Any:
    """Return a validated int/float; bool and non-finite values are rejected."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("{} must be a number, got {!r}".format(location, value))
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("{} must be finite, got {!r}".format(location, value))
    return value


def _parse_numeric_string(value: str, location: str) -> Any:
    stripped = value.strip()
    if _NONFINITE_RE.fullmatch(stripped):
        raise ValueError("{} contains non-finite number {!r}".format(location, value))
    if not _NUMBER_RE.fullmatch(stripped):
        raise ValueError("{} contains invalid numeric value {!r}".format(location, value))
    try:
        number: Any = int(stripped) if _INTEGER_RE.fullmatch(stripped) else float(stripped)
    except (ValueError, OverflowError) as exc:
        raise ValueError("{} contains invalid numeric value {!r}".format(location, value)) from exc
    return _finite_number(number, location)


def _normalize_scalar(value: Any, location: str) -> Any:
    if value is None:
        return None
    if isinstance(value, str):
        if value == "":
            return None
        # Explicit non-finite tokens are errors even in otherwise textual columns.
        if _NONFINITE_RE.fullmatch(value.strip()):
            raise ValueError("{} contains non-finite number {!r}".format(location, value))
        return value
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return _finite_number(value, location)
    raise ValueError(
        "{} must contain a scalar string/number/boolean/null, got {}".format(
            location, type(value).__name__
        )
    )


def _convert_numeric_columns(rows: List[Dict[str, Any]], columns: Sequence[str]) -> None:
    """Convert a column only if all its non-missing values are strictly numeric."""
    for column in columns:
        present = [(row, row[column]) for row in rows if row[column] is not None]
        if not present:
            continue
        if not all(isinstance(value, (str, int, float)) and not isinstance(value, bool)
                   for _, value in present):
            continue
        converted: List[Tuple[Dict[str, Any], Any]] = []
        numeric = True
        for row, value in present:
            location = "column {!r} at {}".format(column, _location_text(row[_SOURCE]))
            if isinstance(value, str):
                if not _NUMBER_RE.fullmatch(value.strip()):
                    # Ordinary text makes a delimited column textual. Explicit
                    # non-finite tokens were already rejected by normalization.
                    numeric = False
                    break
                # A syntactically numeric overflow (for example 1e999) is an
                # invalid non-finite value, not a cue to reclassify it as text.
                value = _parse_numeric_string(value, location)
            else:
                value = _finite_number(value, location)
            converted.append((row, value))
        if numeric:
            for row, value in converted:
                row[column] = value


def _location_text(source: Mapping[str, Any]) -> str:
    if "line" in source:
        return "CSV line {}".format(source["line"])
    return "JSON path {}".format(source.get("path", "<unknown>"))


def _looks_like_json(path: Path, text: str) -> bool:
    if path.suffix.lower() == ".json":
        return True
    if path.suffix.lower() in {".csv", ".tsv"}:
        return False
    return text.lstrip().startswith(("[", "{"))


def _load_json_rows(path: Path) -> Tuple[List[str], List[Dict[str, Any]]]:
    document = _read_json_document(path)
    if isinstance(document, list):
        records = document
        prefix = "$"
    elif isinstance(document, dict):
        present = [key for key in ("data", "records") if key in document]
        if len(present) != 1:
            raise ValueError(
                "{}: JSON object must contain exactly one of 'data' or 'records'; found {}".format(
                    path, present
                )
            )
        key = present[0]
        records = document[key]
        prefix = "$.{}".format(key)
        if not isinstance(records, list):
            raise ValueError("{}: '{}' must be an array of objects".format(path, key))
    else:
        raise ValueError("{}: JSON root must be an array or an object".format(path))

    rows: List[Dict[str, Any]] = []
    columns: List[str] = []
    seen_columns = set()
    for index, record in enumerate(records):
        json_path = "{}[{}]".format(prefix, index)
        if not isinstance(record, dict):
            raise ValueError("{}: {} must be an object".format(path, json_path))
        row: Dict[str, Any] = {}
        for key, value in record.items():
            if key == _SOURCE:
                raise ValueError("{}: {} uses reserved column name '_source'".format(path, json_path))
            if key not in seen_columns:
                seen_columns.add(key)
                columns.append(key)
            row[key] = _normalize_scalar(value, "{} at {}".format(key, json_path))
        row[_SOURCE] = {"format": "json", "path": json_path}
        rows.append(row)

    for row in rows:
        for column in columns:
            row.setdefault(column, None)
    _convert_numeric_columns(rows, columns)
    return columns, rows


def _sniff_delimiter(text: str, suffix: str) -> str:
    fallback = "\t" if suffix == ".tsv" else ","
    if not text.strip():
        raise ValueError("Delimited input is empty")
    try:
        return csv.Sniffer().sniff(text[:16384], delimiters=",\t").delimiter
    except csv.Error:
        return fallback


def _load_delimited_rows(path: Path, text: str) -> Tuple[List[str], List[Dict[str, Any]]]:
    suffix = path.suffix.lower()
    delimiter = _sniff_delimiter(text, suffix)
    stream = io.StringIO(text, newline="")
    reader = csv.reader(stream, delimiter=delimiter)
    try:
        header = next(reader)
    except StopIteration as exc:
        raise ValueError("{}: delimited input has no header".format(path)) from exc
    except csv.Error as exc:
        raise ValueError("{}: cannot read header: {}".format(path, exc)) from exc
    if reader.line_num != 1:
        raise ValueError("{}: CSV/TSV header must occupy line 1".format(path))
    if not header or any(not isinstance(name, str) or not name.strip() for name in header):
        raise ValueError("{}: CSV/TSV header contains an empty column name".format(path))
    if len(set(header)) != len(header):
        raise ValueError("{}: CSV/TSV header contains duplicate column names".format(path))
    if _SOURCE in header:
        raise ValueError("{}: '_source' is a reserved column name".format(path))

    rows: List[Dict[str, Any]] = []
    previous_end = reader.line_num
    while True:
        start_line = previous_end + 1
        try:
            values = next(reader)
        except StopIteration:
            break
        except csv.Error as exc:
            raise ValueError(
                "{}: malformed delimited record beginning at line {}: {}".format(
                    path, start_line, exc
                )
            ) from exc
        previous_end = reader.line_num
        if values == []:  # A physically blank line is not a data record.
            continue
        if len(values) != len(header):
            raise ValueError(
                "{}: line {} has {} fields; header has {} (ragged rows are not allowed)".format(
                    path, start_line, len(values), len(header)
                )
            )
        row = {
            column: _normalize_scalar(value, "column {!r} at CSV line {}".format(column, start_line))
            for column, value in zip(header, values)
        }
        row[_SOURCE] = {"format": "csv", "line": start_line}
        rows.append(row)
    _convert_numeric_columns(rows, header)
    return header, rows


def load_table(path: Any) -> Dict[str, Any]:
    """Load a CSV, TSV, or JSON list-of-dicts table without guessing repeats.

    Args:
        path: Input file path. Text is decoded as ``utf-8-sig`` (UTF-8 with an
            optional BOM). CSV/TSV delimiters are sniffed when possible, with
            the file extension as fallback.

    Returns:
        ``{'columns': [...], 'rows': [...]}``. Each row includes ``_source``;
        this metadata key is not part of ``columns``.

    Raises:
        ValueError: For malformed/ragged data, unsupported JSON shape, nested
            cells, duplicate keys/headers, invalid numeric cells, or NaN and
            infinities. A numeric-chart column containing ordinary text is
            rejected later by :func:`resolve_chart`.
        OSError: If the file cannot be read.
    """
    source = Path(path).expanduser()
    if not source.is_file():
        raise ValueError("Input table is not a regular file: {}".format(source))
    try:
        text = source.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("{} must be valid UTF-8: {}".format(source, exc)) from exc
    if not text.strip():
        raise ValueError("{}: input table is empty".format(source))
    if _looks_like_json(source, text):
        columns, rows = _load_json_rows(source)
    else:
        columns, rows = _load_delimited_rows(source, text)
    return {"columns": columns, "rows": rows}


def _value_key(value: Any) -> Tuple[str, Any]:
    """Hashable, type-aware key; numeric 1 and 1.0 intentionally compare equal."""
    if value is None:
        return ("null", None)
    if isinstance(value, bool):
        return ("boolean", value)
    if isinstance(value, (int, float)):
        return ("number", value)
    if isinstance(value, str):
        return ("string", value)
    raise ValueError("Unsupported scalar type: {}".format(type(value).__name__))


def _exact_equals(left: Any, right: Any) -> bool:
    """Exact equality with numeric int/float interoperability, but bool != 1."""
    if isinstance(left, bool) or isinstance(right, bool):
        return isinstance(left, bool) and isinstance(right, bool) and left == right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return left == right
    if left is None or right is None:
        return left is None and right is None
    return type(left) is type(right) and left == right


def _column_type(values: Iterable[Any]) -> str:
    kinds = set()
    for value in values:
        if value is None:
            continue
        if isinstance(value, bool):
            kinds.add("boolean")
        elif isinstance(value, int):
            kinds.add("integer")
        elif isinstance(value, float):
            kinds.add("number")
        elif isinstance(value, str):
            kinds.add("string")
    if not kinds:
        return "missing"
    if kinds == {"integer"}:
        return "integer"
    if kinds == {"integer", "number"}:
        return "number"
    if len(kinds) == 1:
        return next(iter(kinds))
    return "mixed"


def _duplicate_summary(
    columns: Sequence[str], rows: Sequence[Dict[str, Any]], example_limit: int = 5
) -> Dict[str, Any]:
    groups: Dict[Tuple[Tuple[str, Any], ...], List[Tuple[int, Dict[str, Any]]]] = {}
    for index, row in enumerate(rows):
        key = tuple((column, _value_key(row[column])) for column in columns)
        groups.setdefault(key, []).append((index, row))
    duplicated = [(key, group) for key, group in groups.items() if len(group) > 1]
    examples = []
    for _, group in duplicated[:example_limit]:
        first_row = group[0][1]
        examples.append({
            "values": {column: first_row[column] for column in columns},
            "count": len(group),
            "source_rows": [dict(row[_SOURCE]) for _, row in group],
        })
    return {
        "columns": list(columns),
        "duplicate_group_count": len(duplicated),
        "duplicate_row_count": sum(len(group) for _, group in duplicated),
        "extra_row_count": sum(len(group) - 1 for _, group in duplicated),
        "max_group_size": max((len(group) for _, group in duplicated), default=0),
        "examples": examples,
    }


def profile_table(path: Any, sample_size: int = 5, unique_cap: int = 1000) -> Dict[str, Any]:
    """Profile all rows to expose types, missingness, ranges, and repetition.

    ``sample_size`` controls only displayed samples (default 5), not analysis.
    ``unique_cap`` bounds memory per column. When capped, ``unique_count`` is a
    lower bound and ``unique_count_capped`` is true. Duplicate candidates cover
    the full row, every single column, and column pairs; candidate generation is
    capped for very wide tables. They help an agent assess replication but do
    not decide which columns form an experimental unit.
    """
    if not isinstance(sample_size, int) or isinstance(sample_size, bool) or sample_size < 0:
        raise ValueError("sample_size must be a non-negative integer")
    if not isinstance(unique_cap, int) or isinstance(unique_cap, bool) or unique_cap < 1:
        raise ValueError("unique_cap must be a positive integer")
    source = Path(path).expanduser().resolve()
    table = load_table(source)
    columns: List[str] = table["columns"]
    rows: List[Dict[str, Any]] = table["rows"]
    profiles = []
    for column in columns:
        values = [row[column] for row in rows]
        present = [value for value in values if value is not None]
        inferred = _column_type(values)
        unique_values = set()
        capped = False
        for value in values:
            unique_values.add(_value_key(value))
            if len(unique_values) > unique_cap:
                unique_values = set(list(unique_values)[:unique_cap])
                capped = True
                break
        numeric_values = (
            [_finite_number(value, "profile column {!r}".format(column)) for value in present]
            if inferred in {"integer", "number"} and present
            else []
        )
        profiles.append({
            "name": column,
            "type": inferred,
            "missing_count": sum(value is None for value in values),
            "unique_count": len(unique_values),
            "unique_count_capped": capped,
            "numeric_min": min(numeric_values) if numeric_values else None,
            "numeric_max": max(numeric_values) if numeric_values else None,
        })

    full_duplicate = _duplicate_summary(columns, rows) if columns else {
        "columns": [], "duplicate_group_count": 0, "duplicate_row_count": 0,
        "extra_row_count": 0, "max_group_size": 0, "examples": [],
    }
    candidates: List[Dict[str, Any]] = []
    # Bound quadratic work on very wide tables while retaining all single-column
    # profiles above. For ordinary tables, inspect every one-/two-column key.
    key_columns = columns[:16]
    subsets: Iterable[Tuple[str, ...]] = itertools.chain(
        ((column,) for column in key_columns),
        itertools.combinations(key_columns, 2),
    )
    for subset in subsets:
        summary = _duplicate_summary(subset, rows)
        if summary["duplicate_group_count"]:
            candidates.append(summary)
        if len(candidates) >= 50:
            break

    try:
        text = source.read_text(encoding="utf-8-sig")
        source_format = "json" if _looks_like_json(source, text) else ("tsv" if source.suffix.lower() == ".tsv" else "csv")
    except UnicodeDecodeError:
        source_format = "unknown"  # load_table has already produced the useful error.
    return {
        "source_file": str(source),
        "format": source_format,
        "columns": columns,
        "types": {profile["name"]: profile["type"] for profile in profiles},
        "row_count": len(rows),
        "column_profiles": profiles,
        "sample_rows": rows[:sample_size],
        "full_row_duplicates": full_duplicate,
        "duplicate_candidates": candidates,
        "duplicate_candidates_capped": len(candidates) >= 50,
        "analysis_row_count": len(rows),
    }


def _required_column(data: Mapping[str, Any], key: str, columns: Sequence[str]) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value:
        raise ValueError("chart.data.{} must be a non-empty string".format(key))
    if value not in columns:
        raise ValueError(
            "chart.data.{}={!r} is not present; available columns: {}".format(
                key, value, list(columns)
            )
        )
    return value


def _resolve_input_file(input_dir: Any, file_value: Any) -> Path:
    if not isinstance(file_value, str) or not file_value.strip():
        raise ValueError("chart.data.file must be a non-empty path string")
    base = Path(input_dir).expanduser().resolve(strict=True)
    if not base.is_dir():
        raise ValueError("input_dir is not a directory: {}".format(base))
    try:
        candidate = (base / Path(file_value).expanduser()).resolve(strict=True)
    except OSError as exc:
        raise ValueError("Cannot resolve chart.data.file {!r}: {}".format(file_value, exc)) from exc
    try:
        candidate.relative_to(base)
    except ValueError as exc:
        raise ValueError(
            "chart.data.file escapes input_dir after resolution: {} is outside {}".format(
                candidate, base
            )
        ) from exc
    if not candidate.is_file():
        raise ValueError("chart.data.file is not a regular file: {}".format(candidate))
    return candidate


def _safe_finite_result(value: float, description: str) -> float:
    value = float(value)
    if not math.isfinite(value):
        raise ValueError("{} produced a non-finite result".format(description))
    return value


def _aggregate(values: Sequence[Any], method: str) -> Any:
    try:
        if method == "mean":
            return _safe_finite_result(math.fsum(values) / len(values), "mean aggregation")
        if method == "median":
            return _safe_finite_result(statistics.median(values), "median aggregation")
        if method == "sum":
            return _safe_finite_result(math.fsum(values), "sum aggregation")
    except (OverflowError, ValueError) as exc:
        raise ValueError("{} aggregation failed: {}".format(method, exc)) from exc
    raise ValueError("Unsupported aggregation {!r}".format(method))


def _display_name(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return json.dumps(value, ensure_ascii=False, allow_nan=False)
    raise ValueError("Group/category values must be non-missing scalars")


def _formula_for(method: str) -> str:
    return {
        "none": "value = raw_values[0]; no aggregation",
        "mean": "value = math.fsum(raw_values) / n",
        "median": "value = median(raw_values); even n averages the two central values",
        "sum": "value = math.fsum(raw_values)",
    }[method]


def _error_formula(kind: str, column: Any = None) -> Any:
    if kind == "none":
        return None
    if kind == "source_column":
        return "error = raw_errors[0] from column {!r}".format(column)
    if kind == "sd":
        return "error = sample standard deviation of raw_values (ddof=1)"
    if kind == "se":
        return "error = sample standard deviation / sqrt(n)"
    if kind == "ci95":
        return "error = 1.96 * sample standard deviation / sqrt(n); normal approximation"
    raise ValueError("Unsupported error kind {!r}".format(kind))


def resolve_chart(chart: Mapping[str, Any], input_dir: Any) -> Dict[str, Any]:
    """Resolve one chart specification into plottable values and provenance.

    Required ``chart['data']`` keys are ``file``, ``x_column``, and ``y_column``.
    Optional keys:

    * ``group_column``: creates one series per first-seen group value.
    * ``filters``: a list of ``{'column': name, 'equals': scalar}`` objects.
    * ``category_order``: desired category sequence; omitted observed values
      are appended in first-seen order, never silently dropped.
    * ``aggregation``: ``none`` (default), ``mean``, ``median``, or ``sum``.
      ``none`` rejects repeated rows for a group/category combination.
    * ``series_name``: name for an ungrouped series (defaults to ``y_column``).
    * ``error``: ``{'kind': 'none'|'sd'|'se'|'ci95'|'source_column',
      'column': source_column_name}``. ``sd``, ``se``, and approximate
      ``ci95 = 1.96 * se`` require at least two repeated observations per cell.
      ``source_column`` requires ``aggregation='none'`` and is read per row.

    ``row_map`` contains one entry per category/series cell, including ordered
    source locations, raw y values, raw source errors, formula, n, and value.
    Missing units are returned as the empty string and are deliberately not
    inferred. The input file must resolve inside ``input_dir`` (symlinks and
    ``..`` cannot escape it).
    """
    if not isinstance(chart, Mapping):
        raise ValueError("chart must be an object")
    data = chart.get("data")
    if not isinstance(data, Mapping):
        raise ValueError("chart.data must be an object")
    source = _resolve_input_file(input_dir, data.get("file"))
    table = load_table(source)
    columns: List[str] = table["columns"]
    rows: List[Dict[str, Any]] = table["rows"]
    x_column = _required_column(data, "x_column", columns)
    y_column = _required_column(data, "y_column", columns)
    group_column = data.get("group_column")
    if group_column is not None:
        if not isinstance(group_column, str) or not group_column:
            raise ValueError("chart.data.group_column must be a non-empty string when supplied")
        _required_column(data, "group_column", columns)

    filters = data.get("filters", [])
    if not isinstance(filters, list):
        raise ValueError("chart.data.filters must be a list of exact-equality objects")
    normalized_filters: List[Tuple[str, Any]] = []
    for index, item in enumerate(filters):
        if not isinstance(item, Mapping) or set(item) != {"column", "equals"}:
            raise ValueError(
                "chart.data.filters[{}] must contain exactly 'column' and 'equals'".format(index)
            )
        column = item["column"]
        if not isinstance(column, str) or column not in columns:
            raise ValueError(
                "chart.data.filters[{}].column={!r} is not an available column".format(index, column)
            )
        expected = _normalize_scalar(item["equals"], "chart.data.filters[{}].equals".format(index))
        normalized_filters.append((column, expected))

    aggregation = data.get("aggregation", "none")
    if aggregation not in {"none", "mean", "median", "sum"}:
        raise ValueError("chart.data.aggregation must be one of none/mean/median/sum")
    error_spec = data.get("error", {"kind": "none"})
    if not isinstance(error_spec, Mapping):
        raise ValueError("chart.data.error must be an object")
    unknown_error_fields = set(error_spec) - {"kind", "column"}
    if unknown_error_fields:
        raise ValueError("Unknown chart.data.error fields: {}".format(sorted(unknown_error_fields)))
    error_kind = error_spec.get("kind", "none")
    if error_kind not in {"none", "sd", "se", "ci95", "source_column"}:
        raise ValueError("chart.data.error.kind must be none/sd/se/ci95/source_column")
    error_column = error_spec.get("column")
    if error_kind == "source_column":
        if aggregation != "none":
            raise ValueError(
                "error.kind='source_column' cannot be used with aggregation; use none to avoid invalid error propagation"
            )
        if not isinstance(error_column, str) or error_column not in columns:
            raise ValueError("error.column must name an available source error column")
    elif error_column is not None:
        raise ValueError("error.column is allowed only when error.kind='source_column'")

    if group_column is not None and "series_name" in data:
        raise ValueError("series_name applies only to ungrouped data; group values name grouped series")
    series_name = data.get("series_name", y_column)
    if not isinstance(series_name, str) or not series_name:
        raise ValueError("chart.data.series_name must be a non-empty string")

    selected: List[Tuple[int, Dict[str, Any]]] = []
    for index, row in enumerate(rows):
        if all(_exact_equals(row[column], expected) for column, expected in normalized_filters):
            selected.append((index, row))
    if not selected:
        raise ValueError("No rows remain after applying chart.data.filters")

    category_values: Dict[Tuple[str, Any], Any] = {}
    # A cell stores (source row, numeric y, numeric source error or None).
    groups: Dict[Tuple[str, Any], Dict[str, Any]] = {}
    display_names = {}
    for row_index, row in selected:
        category = row[x_column]
        if category is None:
            raise ValueError("Missing x value at {}".format(_location_text(row[_SOURCE])))
        category_key = _value_key(category)
        category_values.setdefault(category_key, category)
        group_value = row[group_column] if group_column is not None else None
        if group_column is not None and group_value is None:
            raise ValueError("Missing group value at {}".format(_location_text(row[_SOURCE])))
        group_key = _value_key(group_value) if group_column is not None else ("single", None)
        name = _display_name(group_value) if group_column is not None else series_name
        if group_key not in groups:
            if name in display_names and display_names[name] != group_key:
                raise ValueError("Different group values produce the same series name {!r}".format(name))
            display_names[name] = group_key
            groups[group_key] = {"name": name, "cells": {}}
        raw_value = row[y_column]
        if raw_value is None:
            raise ValueError("Missing y value at {}".format(_location_text(row[_SOURCE])))
        value = (
            _parse_numeric_string(raw_value, "y at " + _location_text(row[_SOURCE]))
            if isinstance(raw_value, str)
            else _finite_number(raw_value, "y at " + _location_text(row[_SOURCE]))
        )
        raw_error = None
        if error_kind == "source_column":
            raw_error_value = row[error_column]
            if raw_error_value is None:
                raise ValueError("Missing source error at {}".format(_location_text(row[_SOURCE])))
            raw_error = (
                _parse_numeric_string(raw_error_value, "source error at " + _location_text(row[_SOURCE]))
                if isinstance(raw_error_value, str)
                else _finite_number(raw_error_value, "source error at " + _location_text(row[_SOURCE]))
            )
            if raw_error < 0:
                raise ValueError("Source error must be non-negative at {}".format(_location_text(row[_SOURCE])))
        cells = groups[group_key]["cells"]
        cells.setdefault(category_key, []).append((row, value, raw_error))

    if aggregation == "none":
        for group_info in groups.values():
            for category_key, observations in group_info["cells"].items():
                if len(observations) != 1:
                    locations = [_location_text(item[0][_SOURCE]) for item in observations]
                    raise ValueError(
                        "aggregation='none' found duplicate group/category cell {!r}/{!r}: {}".format(
                            group_info["name"], category_values[category_key], locations
                        )
                    )

    ordered_categories: List[Any]
    category_order = data.get("category_order")
    if category_order is None:
        ordered_categories = list(category_values.values())
    else:
        if not isinstance(category_order, list):
            raise ValueError("chart.data.category_order must be a list")
        ordered_categories = []
        used = set()
        for index, category in enumerate(category_order):
            if not isinstance(category, (str, int, float, bool)) or category is None:
                raise ValueError("category_order[{}] must be a non-missing scalar".format(index))
            _finite_number(category, "category_order[{}]".format(index)) if isinstance(category, float) else None
            key = _value_key(category)
            if key in used:
                raise ValueError("category_order contains duplicate category {!r}".format(category))
            if key not in category_values:
                raise ValueError("category_order contains unobserved category {!r}".format(category))
            used.add(key)
            ordered_categories.append(category_values[key])
        for key, category in category_values.items():
            if key not in used:
                ordered_categories.append(category)

    series_list: List[Dict[str, Any]] = []
    row_map: List[Dict[str, Any]] = []
    # Build values series-major, but row_map category-major for direct cell lookup.
    for group_key, group_info in groups.items():
        values_output: List[Any] = []
        errors_output: List[Any] = []
        for category in ordered_categories:
            category_key = _value_key(category)
            observations = group_info["cells"].get(category_key)
            if observations is None:
                raise ValueError(
                    "Group {!r} has no observations for category {!r}; missing cells are not zero-filled".format(
                        group_info["name"], category
                    )
                )
            raw_values = [item[1] for item in observations]
            value = raw_values[0] if aggregation == "none" else _aggregate(raw_values, aggregation)
            error_value = None
            if error_kind in {"sd", "se", "ci95"}:
                n = len(raw_values)
                if n < 2:
                    raise ValueError(
                        "error.kind='{}' requires n>=2 for group {!r}, category {!r}; got n={}".format(
                            error_kind, group_info["name"], category, n
                        )
                    )
                mean = _safe_finite_result(math.fsum(raw_values) / n, "error mean")
                try:
                    variance = math.fsum((number - mean) ** 2 for number in raw_values) / (n - 1)
                    sd = math.sqrt(variance)
                except (OverflowError, ValueError) as exc:
                    raise ValueError("Could not calculate error for group {!r}, category {!r}: {}".format(
                        group_info["name"], category, exc
                    )) from exc
                sd = _safe_finite_result(sd, "standard deviation")
                if error_kind == "sd":
                    error_value = sd
                elif error_kind == "se":
                    error_value = _safe_finite_result(sd / math.sqrt(n), "standard error")
                else:
                    error_value = _safe_finite_result(1.96 * sd / math.sqrt(n), "approximate ci95")
            elif error_kind == "source_column":
                error_value = observations[0][2]
            values_output.append(value)
            errors_output.append(error_value)
        series_list.append({"name": group_info["name"], "values": values_output, "errors": errors_output})

    group_items = list(groups.items())
    for category_index, category in enumerate(ordered_categories):
        category_key = _value_key(category)
        for series_index, (group_key, group_info) in enumerate(group_items):
            observations = group_info["cells"][category_key]
            raw_values = [item[1] for item in observations]
            entry = {
                "category_index": category_index,
                "series_index": series_index,
                "category": category,
                "series_name": group_info["name"],
                "source_rows": [dict(item[0][_SOURCE]) for item in observations],
                "raw_values": raw_values,
                "raw_errors": [item[2] for item in observations],
                "aggregation": aggregation,
                "formula": _formula_for(aggregation),
                "error_formula": _error_formula(error_kind, error_column),
                "n": len(observations),
                "value": series_list[series_index]["values"][category_index],
                "error": series_list[series_index]["errors"][category_index],
            }
            row_map.append(entry)

    unit = data.get("unit", "")
    if unit is None:
        unit = ""
    if not isinstance(unit, str):
        raise ValueError("chart.data.unit must be a string when supplied; no unit is inferred")
    x_label = data.get("x_label", x_column)
    y_label = data.get("y_label", y_column)
    if not isinstance(x_label, str) or not isinstance(y_label, str):
        raise ValueError("chart.data.x_label and y_label must be strings when supplied")
    result = {
        "categories": ordered_categories,
        "series": series_list,
        "row_map": row_map,
        "x_label": x_label,
        "y_label": y_label,
        "unit": unit,
        "source_file": str(source),
        "error_kind": error_kind,
        "error_note": (
            "ci95 = 1.96 * se; normal approximation, not an exact Student-t interval."
            if error_kind == "ci95" else ""
        ),
    }
    # Validate JSON safety at the API boundary, not only in the CLI.
    _canonical_json(result)
    return result


def _canonical_json(value: Any) -> str:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise ValueError("Resolution is not finite, JSON-serializable data: {}".format(exc)) from exc


def resolution_digest(resolution: Mapping[str, Any]) -> str:
    """Return stable SHA256 hex for canonical compact UTF-8 resolution JSON.

    Object keys are sorted recursively; list order (categories, series, and
    provenance) is preserved. No whitespace or platform newline enters the hash.
    """
    canonical = _canonical_json(resolution)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _write_json(path: Any, value: Any) -> None:
    destination = Path(path).expanduser()
    if destination.exists() and destination.is_dir():
        raise ValueError("--out must name a file, not a directory: {}".format(destination))
    destination.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(
        value,
        ensure_ascii=False,
        indent=2,
        sort_keys=True,
        allow_nan=False,
    ) + "\n"
    destination.write_text(text, encoding="utf-8", newline="\n")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    subparsers = parser.add_subparsers(dest="command", required=True)
    profile = subparsers.add_parser("profile", help="profile all rows of a table")
    profile.add_argument("--input", required=True, help="CSV/TSV/JSON input file")
    profile.add_argument("--out", required=True, help="UTF-8 JSON output file")
    resolve = subparsers.add_parser("resolve", help="resolve one panel chart binding")
    resolve.add_argument("--spec", required=True, help="JSON specification containing panels")
    resolve.add_argument("--panel-id", required=True, help="panel id to resolve")
    resolve.add_argument("--input", required=True, help="allowed input data directory")
    resolve.add_argument("--out", required=True, help="UTF-8 JSON output file")
    return parser


def main(argv: Any = None) -> int:
    """Command-line entry point; returns 0 on success and exits 1 on user error."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "profile":
            output = profile_table(args.input)
        else:
            spec_path = Path(args.spec).expanduser()
            if not spec_path.is_file():
                raise ValueError("--spec is not a regular file: {}".format(spec_path))
            spec = _read_json_document(spec_path)
            if not isinstance(spec, dict) or not isinstance(spec.get("panels"), list):
                raise ValueError("Specification must be an object containing a panels array")
            matches = [
                panel for panel in spec["panels"]
                if isinstance(panel, dict) and str(panel.get("id")) == args.panel_id
            ]
            if not matches:
                raise ValueError("No panel with id {!r} exists in specification".format(args.panel_id))
            if len(matches) != 1:
                raise ValueError("Panel id {!r} is duplicated in specification".format(args.panel_id))
            if "chart" not in matches[0]:
                raise ValueError("Panel {!r} has no chart object".format(args.panel_id))
            output = resolve_chart(matches[0]["chart"], args.input)
            # The digest is calculated over the resolution itself and is not
            # inserted into that object, avoiding a self-referential definition.
        _write_json(args.out, output)
    except (OSError, ValueError, TypeError) as exc:
        parser.exit(1, "error: {}\n".format(exc))
    return 0


if __name__ == "__main__":
    sys.exit(main())
