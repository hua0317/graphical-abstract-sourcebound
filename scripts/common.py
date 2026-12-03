"""Shared, deterministic helpers for the source-bound graphical abstract Skill."""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import unicodedata
from pathlib import Path
from typing import Any, Dict, Iterable


def read_json(path: os.PathLike | str) -> Any:
    with open(path, "r", encoding="utf-8-sig") as handle:
        return json.load(handle)


def write_text(path: os.PathLike | str, text: str) -> None:
    """Atomically write UTF-8 text without machine-specific newline conversion."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=target.name + ".", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(tmp, target)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_json(path: os.PathLike | str, value: Any) -> None:
    write_text(path, json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n")


def sha256_file(path: os.PathLike | str, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            block = handle.read(chunk_size)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def normalise_evidence(text: str) -> str:
    """Normalise PDF typography solely for locating a quote; never alter stored quotes."""
    text = unicodedata.normalize("NFKC", text or "")
    text = text.replace("ﬁ", "fi").replace("ﬂ", "fl")
    text = re.sub(r"(\w)-\s*\n\s*(\w)", r"\1\2", text)
    return re.sub(r"\s+", " ", text).strip().casefold()


def safe_id(value: Any) -> str:
    text = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(value)).strip("-.")
    return text or "item"


def relative_input_path(input_dir: os.PathLike | str, relative: str) -> Path:
    """Resolve a declared input and prevent absolute/.. or symlink escape."""
    root = Path(input_dir).resolve()
    candidate = (root / relative).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"Input path escapes input directory: {relative}") from exc
    if not candidate.is_file():
        raise FileNotFoundError(f"Input file not found: {relative}")
    return candidate


def case_identifier(case: Dict[str, Any]) -> str:
    for key in ("case_id", "id", "caseId"):
        value = case.get(key)
        if value is not None and str(value).strip():
            return str(value)
    return "unknown_case"


def artifact_record(path: Path, output_dir: Path, mime: str | None = None) -> Dict[str, Any]:
    suffixes = {".svg": "image/svg+xml", ".png": "image/png", ".pdf": "application/pdf", ".json": "application/json", ".md": "text/markdown"}
    return {
        "path": path.relative_to(output_dir).as_posix(),
        "bytes": path.stat().st_size,
        "sha256": sha256_file(path),
        "mime": mime or suffixes.get(path.suffix.lower(), "application/octet-stream"),
    }


def base_result(case: Dict[str, Any], status: str = "partial", reason: str = "Case processing has not completed.") -> Dict[str, Any]:
    """Create an honest contract-preserving stub before expensive input processing."""
    contract = case.get("output_contract", {})
    fields = list(contract.keys()) if isinstance(contract, dict) else []
    values = {key: None for key in fields}
    result = {
        "schema_version": "source-bound-graphical-abstract/3.0",
        "case_id": case_identifier(case),
        "status": status,
        "status_reason": reason,
        "output_contract": contract,
        "result": dict(values),
        "sources": [],
        "evidence": [],
        "uncertainties": [],
        "change_records": [],
        "artifacts": [],
        "exceptions": [reason] if status != "success" else [],
    }
    result.update(values)
    return result
