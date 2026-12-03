#!/usr/bin/env python3
"""Pre-flight checks for a portable Skill submission package.

Only the Python standard library is used.  Python sources are parsed with
:func:`ast.parse`; this script neither imports package modules nor compiles them.
The default package root is the parent of this script's parent directory.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import ast
from dataclasses import dataclass, field
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import stat
from typing import Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import unquote

MAX_FILES = 50
MAX_FILE_BYTES = 500 * 1024
MAX_TOTAL_BYTES = 2 * 1024 * 1024
ALLOWED_EXTENSIONS = {".md", ".py", ".json", ".yaml", ".yml", ".txt", ".csv", ".tsv"}
EXPLICITLY_FORBIDDEN_EXTENSIONS = {".pdf", ".png", ".pyc", ".log", ".jsonl"}
FORBIDDEN_DIRECTORY_NAMES = {"__pycache__", "outputs", "results"}
NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
TRIGGER_CONTEXT_RE = re.compile(
    r"(?:当|用于|适用于|应在|触发|使用场景|请求.*时|需要.*时|任务.*时)"
    r"|(?:\buse\s+(?:this\s+skill\s+)?(?:when|whenever|for)\b"
    r"|\bwhen(?:ever)?\b|\btrigger(?:s|ed|ing)?\b"
    r"|\bif\s+(?:the\s+)?user\b|\bon\s+request\b)",
    re.IGNORECASE,
)
EXAMPLE_PATH_RE = re.compile(
    r"(?:^|[/_.-])(examples?|minimal|demo|示例)(?:$|[/_.-])", re.IGNORECASE
)
EXAMPLE_HEADING_RE = re.compile(
    r"^(#{1,6})\s+.*(?:minimal\s+example|minimum\s+example|最小示例|示例)\s*$",
    re.IGNORECASE,
)
SYNTHETIC_LABEL_RE = re.compile(r"\bsynthetic\b|合成|示例", re.IGNORECASE)
NEGATED_RESULT_RE = re.compile(
    r"(?:不代表|并非|不是|没有|不含|无正式|不得|禁止|不可|不能|不应|仅作|仅供)"
    r"|(?:\b(?:no|not|never|without|does\s+not|do\s+not|is\s+not|are\s+not)\b)",
    re.IGNORECASE,
)
FORMAL_RESULT_PATTERNS = (
    re.compile(r"(?:正式|官方)(?:评测|评估|测试|榜单)?(?:成绩|分数|得分|结果|排名)"),
    re.compile(
        r"(?:本(?:方法|方案|模型|示例|skill)|我们).{0,60}"
        r"(?:达到|取得|获得|提升|领先|排名|准确率|通过率|得分|成绩)", re.IGNORECASE
    ),
    re.compile(
        r"\b(?:official|benchmark)\s+(?:score|result|results|rank|ranking|accuracy|performance)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:we|our(?:\s+(?:skill|method|model|approach|example))?|"
        r"this\s+(?:skill|method|model|approach|example))\b.{0,100}"
        r"\b(?:achiev(?:e|es|ed)|obtain(?:s|ed)?|score[sd]?|outperform(?:s|ed)?|"
        r"state[- ]of[- ]the[- ]art)\b",
        re.IGNORECASE,
    ),
)
NUMERIC_RESULT_RE = re.compile(
    r"(?:准确率|通过率|得分|成绩|accuracy|pass\s+rate|f1(?:\s+score)?|benchmark\s+score)"
    r"\s*(?:为|达到|[:=])\s*\d+(?:\.\d+)?\s*%?",
    re.IGNORECASE,
)
PEM_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN(?:[ \t]+[A-Z0-9]+)*[ \t]+PRIVATE KEY(?:[ \t]+BLOCK)?-----"
)
PUTTY_PRIVATE_KEY_RE = re.compile("PuTTY-User-Key-" + "File-", re.IGNORECASE)
TOKEN_PREFIXES = tuple(
    (label, "".join(parts))
    for label, parts in (
        ("Bohrium access-token prefix", ("asp", "_")),
        ("GitHub classic-token prefix", ("ghp", "_")),
        ("GitHub fine-grained-token prefix", ("github_pat", "_")),
    )
)
MARKDOWN_LINK_RE = re.compile(
    r"!?\[[^\]]*\]\(\s*(?:<([^>]+)>|([^\s)]+))(?:\s+[^)]*)?\)"
)
MARKDOWN_REFERENCE_RE = re.compile(
    r"(?m)^\s{0,3}\[[^\]]+\]:\s*(?:<([^>]+)>|(\S+))"
)
HTML_REFERENCE_RE = re.compile(
    r"\b(?:href|src)\s*=\s*(?:\"([^\"]+)\"|'([^']+)')", re.IGNORECASE
)
GITHUB_REPOSITORY_RE = re.compile(
    r"^https://github\.com/hua0317/([A-Za-z0-9_.-]+?)(?:\.git)?/?$"
)


@dataclass
class Finding:
    code: str
    message: str
    path: str = ""


@dataclass
class FileRecord:
    path: Path
    relative: str
    size: int
    text: Optional[str] = None


@dataclass
class Report:
    root: Path
    issues: List[Finding] = field(default_factory=list)
    stats: Dict[str, object] = field(default_factory=dict)
    _seen: set = field(default_factory=set, repr=False)

    def error(self, code: str, message: str, relative: str = "") -> None:
        finding = Finding(code=code, message=message, path=relative)
        key = (finding.code, finding.path, finding.message)
        if key not in self._seen:
            self._seen.add(key)
            self.issues.append(finding)


def _line_number(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def _display_path(root: Path, path: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return str(path)


def _walk_package(root: Path, report: Report) -> Tuple[List[FileRecord], int, int]:
    """Inventory all entries without following symbolic links."""
    records: List[FileRecord] = []
    directory_count = 0
    symlink_count = 0

    def visit(directory: Path, prefix: str) -> None:
        nonlocal directory_count, symlink_count
        try:
            with os.scandir(str(directory)) as iterator:
                entries = sorted(iterator, key=lambda item: (item.name.casefold(), item.name))
        except OSError as exc:
            report.error("directory_read_error", str(exc), prefix or ".")
            return
        for entry in entries:
            path = Path(entry.path)
            relative = "{}/{}".format(prefix, entry.name) if prefix else entry.name
            try:
                metadata = entry.stat(follow_symlinks=False)
            except OSError as exc:
                report.error("entry_stat_error", str(exc), relative)
                continue
            mode = metadata.st_mode
            if stat.S_ISLNK(mode):
                symlink_count += 1
                report.error("symlink_forbidden", "Symbolic links must not be packaged.", relative)
                continue
            if stat.S_ISDIR(mode):
                directory_count += 1
                if entry.name.casefold() in FORBIDDEN_DIRECTORY_NAMES:
                    if entry.name.casefold() == "__pycache__":
                        report.error(
                            "cache_directory_forbidden",
                            "Python bytecode cache directories must not be packaged.",
                            relative,
                        )
                    else:
                        report.error(
                            "formal_output_directory_forbidden",
                            "Formal-case outputs/results directories must not be packaged.",
                            relative,
                        )
                visit(path, relative)
                continue
            if not stat.S_ISREG(mode):
                report.error("non_regular_file", "Only regular files may be packaged.", relative)
                continue
            records.append(FileRecord(path=path, relative=relative, size=metadata.st_size))

    visit(root, "")
    records.sort(key=lambda item: (item.relative.casefold(), item.relative))
    return records, directory_count, symlink_count


def _check_file(record: FileRecord, report: Report) -> None:
    suffix = record.path.suffix.casefold()
    if not suffix:
        report.error(
            "extension_missing",
            "Extensionless special files are not accepted; use an allowed text extension.",
            record.relative,
        )
    elif suffix in EXPLICITLY_FORBIDDEN_EXTENSIONS:
        report.error(
            "explicitly_forbidden_extension",
            "The {} file type is explicitly forbidden.".format(suffix),
            record.relative,
        )
    elif suffix not in ALLOWED_EXTENSIONS:
        report.error(
            "extension_forbidden",
            "Only {} are allowed.".format(", ".join(sorted(ALLOWED_EXTENSIONS))),
            record.relative,
        )
    if record.size > MAX_FILE_BYTES:
        report.error(
            "file_too_large",
            "{} bytes exceeds the per-file limit of {} bytes; content was not read.".format(
                record.size, MAX_FILE_BYTES
            ),
            record.relative,
        )
        return
    try:
        raw = record.path.read_bytes()
    except OSError as exc:
        report.error("file_read_error", str(exc), record.relative)
        return
    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        report.error(
            "utf8_required",
            "File is not strict UTF-8 text (byte {}: {}).".format(exc.start, exc.reason),
            record.relative,
        )
        return
    if "\x00" in text:
        report.error("binary_nul_forbidden", "NUL bytes are not valid package text.", record.relative)
        return
    record.text = text


def _check_python(records: Iterable[FileRecord], report: Report) -> Tuple[int, int]:
    python_count = 0
    parsed_count = 0
    for record in records:
        if record.path.suffix.casefold() != ".py":
            continue
        python_count += 1
        if record.text is None:
            continue
        try:
            ast.parse(record.text, filename=record.relative, mode="exec")
        except SyntaxError as exc:
            location = str(exc.lineno) if exc.lineno is not None else "unknown"
            report.error(
                "python_syntax_error",
                "ast.parse failed at line {}: {}".format(location, exc.msg),
                record.relative,
            )
        except (ValueError, TypeError) as exc:
            report.error("python_parse_error", "ast.parse failed: {}".format(exc), record.relative)
        else:
            parsed_count += 1
    return python_count, parsed_count


def _check_credentials(records: Iterable[FileRecord], report: Report) -> int:
    matches = 0
    for record in records:
        if record.text is None:
            continue
        text = record.text
        for label, prefix in TOKEN_PREFIXES:
            for match in re.finditer(re.escape(prefix), text):
                matches += 1
                report.error(
                    "credential_token_prefix",
                    "{} found at line {}; remove the credential (value redacted).".format(
                        label, _line_number(text, match.start())
                    ),
                    record.relative,
                )
        for label, pattern, code in (
            ("PEM private-key marker", PEM_PRIVATE_KEY_RE, "credential_private_key"),
            ("PuTTY private-key marker", PUTTY_PRIVATE_KEY_RE, "credential_private_key"),
        ):
            for match in pattern.finditer(text):
                matches += 1
                report.error(
                    code,
                    "{} found at line {}; private keys must not be packaged.".format(
                        label, _line_number(text, match.start())
                    ),
                    record.relative,
                )
    return matches


def _unquote_scalar(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] == "'":
        return value[1:-1].replace("''", "'")
    if len(value) >= 2 and value[0] == value[-1] == '"':
        try:
            # YAML's ordinary double-quoted scalars use familiar JSON escapes.
            import json

            decoded = json.loads(value)
            return decoded if isinstance(decoded, str) else value
        except Exception:
            return value[1:-1]
    return value


def _parse_frontmatter(text: str) -> Tuple[Optional[Dict[str, str]], List[str]]:
    errors: List[str] = []
    text = text.lstrip("\ufeff")
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None, ["SKILL.md must begin with a YAML frontmatter delimiter '---'."]
    closing = None
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            closing = index
            break
    if closing is None:
        return None, ["SKILL.md frontmatter has no closing '---' delimiter."]

    values: Dict[str, str] = {}
    index = 1
    while index < closing:
        line = lines[index]
        if not line.strip() or line.lstrip().startswith("#"):
            index += 1
            continue
        if line[:1].isspace():
            errors.append("Unexpected indented frontmatter line {}.".format(index + 1))
            index += 1
            continue
        match = re.match(r"^([A-Za-z_][A-Za-z0-9_-]*)\s*:\s*(.*)$", line)
        if not match:
            errors.append("Invalid frontmatter line {}.".format(index + 1))
            index += 1
            continue
        key, value = match.group(1), match.group(2).strip()
        if key in values:
            errors.append("Duplicate frontmatter field {!r}.".format(key))
        if value in {"|", ">", "|-", ">-", "|+", ">+"}:
            folded = value.startswith(">")
            block: List[str] = []
            index += 1
            while index < closing and (not lines[index].strip() or lines[index][:1].isspace()):
                block.append(lines[index].strip())
                index += 1
            values[key] = (" " if folded else "\n").join(block).strip()
            continue
        if value.startswith("[") or value.startswith("{"):
            errors.append("Frontmatter field {!r} must be a scalar string.".format(key))
        values[key] = _unquote_scalar(value)
        index += 1
    return values, errors


def _check_skill(records: Dict[str, FileRecord], report: Report) -> Optional[str]:
    record = records.get("SKILL.md")
    if record is None:
        report.error("skill_missing", "Root SKILL.md is required.", "SKILL.md")
        return None
    if record.text is None:
        report.error("skill_unreadable", "SKILL.md must be readable UTF-8 text.", "SKILL.md")
        return None
    metadata, errors = _parse_frontmatter(record.text)
    for message in errors:
        report.error("skill_frontmatter", message, "SKILL.md")
    if metadata is None:
        return record.text
    unexpected = sorted(set(metadata) - {"name", "description"})
    missing = sorted({"name", "description"} - set(metadata))
    if unexpected:
        report.error(
            "skill_frontmatter_fields",
            "Only name/description are allowed; unexpected field(s): {}.".format(
                ", ".join(unexpected)
            ),
            "SKILL.md",
        )
    if missing:
        report.error(
            "skill_frontmatter_fields",
            "Missing required field(s): {}.".format(", ".join(missing)),
            "SKILL.md",
        )
    name = metadata.get("name", "").strip()
    if not name or not NAME_RE.fullmatch(name):
        report.error(
            "skill_name_format",
            "name must be lowercase kebab-case (for example, graphical-abstract).",
            "SKILL.md",
        )
    description = metadata.get("description", "").strip()
    if not description:
        report.error("skill_description_empty", "description must not be empty.", "SKILL.md")
    elif not TRIGGER_CONTEXT_RE.search(description):
        report.error(
            "skill_description_trigger",
            "description must state a trigger context (what to use it for and when/if to use it).",
            "SKILL.md",
        )
    return record.text


def _reference_target(match: re.Match) -> str:
    return next((group for group in match.groups() if group is not None), "").strip()


def _markdown_targets(text: str) -> Iterable[Tuple[str, int]]:
    for pattern in (MARKDOWN_REFERENCE_RE, MARKDOWN_LINK_RE, HTML_REFERENCE_RE):
        for match in pattern.finditer(text):
            target = _reference_target(match)
            if target:
                yield target, _line_number(text, match.start())


def _safe_package_path(root: Path, raw_target: str) -> Tuple[Optional[Path], str]:
    """Resolve a package-local target without mistaking web URLs for files."""
    target = raw_target.strip()
    if not target or target.startswith("#"):
        return None, "ignored"
    if target.startswith(("http://", "https://", "mailto:", "data:", "//")):
        return None, "ignored"
    if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", target) and not re.match(r"^[A-Za-z]:[\\/]", target):
        return None, "ignored"
    target = unquote(target.split("#", 1)[0].split("?", 1)[0])
    if not target:
        return None, "ignored"
    if "\x00" in target:
        return None, "invalid"
    windows = PureWindowsPath(target)
    if windows.drive or target.startswith(("/", "\\")):
        # A single POSIX-rooted link is package-root-relative; drives/UNC are not.
        if target.startswith("/") and not target.startswith("//") and not windows.drive:
            target = target.lstrip("/")
        else:
            return None, "invalid"
    target = target.replace("\\", "/")
    raw_parts = target.split("/")
    if not raw_parts or any(part in {"", ".", ".."} for part in raw_parts):
        return None, "invalid"
    relative = PurePosixPath(*raw_parts)
    candidate = root.joinpath(*relative.parts)
    try:
        candidate.resolve(strict=False).relative_to(root.resolve(strict=False))
    except (OSError, ValueError):
        return None, "invalid"
    return candidate, relative.as_posix()


def _check_markdown_references(
    root: Path, records: Iterable[FileRecord], report: Report
) -> Tuple[int, int]:
    checked = 0
    missing = 0
    for record in records:
        if record.path.suffix.casefold() != ".md" or record.text is None:
            continue
        for raw_target, line in _markdown_targets(record.text):
            candidate, normalized = _safe_package_path(root, raw_target)
            if candidate is None:
                if normalized == "invalid":
                    report.error(
                        "local_reference_invalid",
                        "Line {} has a non-package-local or escaping resource path: {!r}.".format(
                            line, raw_target
                        ),
                        record.relative,
                    )
                continue
            checked += 1
            try:
                exists = candidate.exists()
                if not exists:
                    # Standard Markdown resolves ordinary relative links beside
                    # the containing document, not only beside the package root.
                    document_candidate, _ = _safe_package_path(record.path.parent, raw_target)
                    if document_candidate is not None:
                        exists = document_candidate.exists()
            except OSError:
                exists = False
            if not exists:
                missing += 1
                report.error(
                    "local_reference_missing",
                    "Line {} references missing local resource {!r}.".format(line, normalized),
                    record.relative,
                )
    return checked, missing


def _relative_file_path(root: Path, value: str) -> Tuple[Optional[Path], str]:
    candidate, normalized = _safe_package_path(root, value)
    if candidate is None or normalized == "ignored":
        return None, ""
    return candidate, normalized


def _check_github_url(root: Path, records: Dict[str, FileRecord], report: Report) -> int:
    record = records.get("GITHUB_URL.txt")
    if record is None:
        report.error(
            "github_url_missing", "Root GITHUB_URL.txt is required.", "GITHUB_URL.txt"
        )
        return 0
    if record.text is None:
        report.error(
            "github_url_unreadable", "GITHUB_URL.txt must be readable UTF-8 text.", record.relative
        )
        return 0
    lines = record.text.lstrip("\ufeff").splitlines()
    if not lines or not lines[0].strip():
        report.error("github_url_first_line", "The first line must be a public repository URL.", record.relative)
        return 0
    url = lines[0].strip()
    match = GITHUB_REPOSITORY_RE.fullmatch(url)
    repository = match.group(1) if match else ""
    if repository.endswith(".git"):
        repository = repository[:-4]
    if not match or not repository.strip(".") or repository in {".", ".."}:
        report.error(
            "github_url_repository",
            "Line 1 must be exactly https://github.com/hua0317/<repository> (optional .git or '/').",
            record.relative,
        )
    else:
        report.stats["github_repository"] = "hua0317/{}".format(repository)
    if len(lines) >= 2 and lines[1].strip():
        value = lines[1].strip()
        candidate, normalized = _relative_file_path(root, value)
        if candidate is None or not normalized:
            report.error(
                "github_url_artifact_relative",
                "Line 2 must be a relative file inside the package: {!r}.".format(value),
                record.relative,
            )
        else:
            try:
                is_file = candidate.is_file()
            except OSError:
                is_file = False
            if not is_file:
                report.error(
                    "github_url_artifact_missing",
                    "Line 2 file does not exist or is not a regular file: {!r}.".format(normalized),
                    record.relative,
                )
    for index, line in enumerate(lines[2:], start=3):
        if line.strip():
            report.error(
                "github_url_extra_lines",
                "Only repository URL and one optional package artifact are allowed (extra line {}).".format(
                    index
                ),
                record.relative,
            )
    return 1


def _example_sections(skill_text: Optional[str]) -> List[Tuple[int, str]]:
    if not skill_text:
        return []
    lines = skill_text.splitlines()
    headings: List[Tuple[int, int, re.Match]] = []
    for index, line in enumerate(lines):
        match = EXAMPLE_HEADING_RE.match(line.strip())
        if match:
            headings.append((index, len(match.group(1)), match))
    sections: List[Tuple[int, str]] = []
    for position, (start, level, _match) in enumerate(headings):
        end = len(lines)
        for index in range(start + 1, len(lines)):
            other = re.match(r"^(#{1,6})\s+", lines[index].strip())
            if other and len(other.group(1)) <= level:
                end = index
                break
        sections.append((start + 1, "\n".join(lines[start:end])))
    return sections


def _check_formal_result_claims(path: str, text: str, report: Report, base_line: int = 1) -> int:
    count = 0
    for offset, line in enumerate(text.splitlines()):
        if NEGATED_RESULT_RE.search(line):
            continue
        matched = any(pattern.search(line) for pattern in FORMAL_RESULT_PATTERNS)
        if path.casefold().endswith((".md", ".txt")) and NUMERIC_RESULT_RE.search(line):
            matched = True
        if matched:
            count += 1
            report.error(
                "example_formal_result_claim",
                "Example line {} appears to claim formal/official performance; keep examples synthetic and non-benchmarked.".format(
                    base_line + offset
                ),
                path,
            )
    return count


def _check_minimal_examples(
    records: Iterable[FileRecord], skill_text: Optional[str], report: Report
) -> Tuple[int, int]:
    example_records = [
        record for record in records if EXAMPLE_PATH_RE.search(record.relative)
    ]
    sections = _example_sections(skill_text)
    if not example_records and not sections:
        report.error(
            "minimal_example_missing",
            "Provide a minimal example (an examples/demo path or a clearly marked SKILL.md example section).",
            "SKILL.md",
        )
        return 0, 0
    labelled = False
    claim_count = 0
    for record in example_records:
        if record.text is None:
            continue
        if SYNTHETIC_LABEL_RE.search(record.text):
            labelled = True
        claim_count += _check_formal_result_claims(record.relative, record.text, report)
    for line, text in sections:
        if SYNTHETIC_LABEL_RE.search(text):
            labelled = True
        claim_count += _check_formal_result_claims("SKILL.md", text, report, line)
    if not labelled:
        report.error(
            "minimal_example_label",
            "The minimal example must be explicitly labelled 'synthetic', '合成', or '示例'.",
            example_records[0].relative if example_records else "SKILL.md",
        )
    return len(example_records) + len(sections), claim_count


def run_precheck(root: os.PathLike | str) -> Report:
    root_path = Path(os.path.abspath(os.path.expanduser(os.fspath(root))))
    report = Report(root=root_path)
    try:
        metadata = root_path.lstat()
    except OSError as exc:
        report.error("root_missing", "Skill root cannot be read: {}".format(exc), ".")
        report.stats.update({"file_count": 0, "total_bytes": 0})
        return report
    if stat.S_ISLNK(metadata.st_mode):
        report.error("root_symlink_forbidden", "Skill root must not be a symbolic link.", ".")
        report.stats.update({"file_count": 0, "total_bytes": 0})
        return report
    if not stat.S_ISDIR(metadata.st_mode):
        report.error("root_not_directory", "Skill root is not a directory.", ".")
        report.stats.update({"file_count": 0, "total_bytes": 0})
        return report

    records, directory_count, symlink_count = _walk_package(root_path, report)
    total_bytes = sum(record.size for record in records)
    largest = max((record.size for record in records), default=0)
    if len(records) > MAX_FILES:
        report.error(
            "too_many_files",
            "{} files exceeds the limit of {}.".format(len(records), MAX_FILES),
            ".",
        )
    if total_bytes > MAX_TOTAL_BYTES:
        report.error(
            "package_too_large",
            "{} total bytes exceeds the limit of {}.".format(total_bytes, MAX_TOTAL_BYTES),
            ".",
        )
    for record in records:
        _check_file(record, report)
    by_relative = {record.relative: record for record in records}
    python_count, parsed_count = _check_python(records, report)
    credential_count = _check_credentials(records, report)
    skill_text = _check_skill(by_relative, report)
    github_count = _check_github_url(root_path, by_relative, report)
    reference_count, missing_reference_count = _check_markdown_references(root_path, records, report)
    example_count, formal_claim_count = _check_minimal_examples(records, skill_text, report)
    report.stats.update(
        {
            "directory_count": directory_count,
            "file_count": len(records),
            "file_limit": MAX_FILES,
            "total_bytes": total_bytes,
            "total_byte_limit": MAX_TOTAL_BYTES,
            "largest_file_bytes": largest,
            "per_file_byte_limit": MAX_FILE_BYTES,
            "utf8_text_files": sum(record.text is not None for record in records),
            "python_files": python_count,
            "python_ast_parsed": parsed_count,
            "symlink_count": symlink_count,
            "credential_matches": credential_count,
            "local_references_checked": reference_count,
            "missing_local_references": missing_reference_count,
            "minimal_example_units": example_count,
            "formal_result_claims": formal_claim_count,
            "github_url_files": github_count,
        }
    )
    return report


def format_report(report: Report) -> str:
    lines = [
        "=== SKILL PACKAGE PRECHECK ===",
        "status: {}".format("FAIL" if report.issues else "PASS"),
        "root: {}".format(report.root),
        "",
        "[statistics]",
    ]
    for key, value in report.stats.items():
        lines.append("{}: {}".format(key, value))
    lines.append("issue_count: {}".format(len(report.issues)))
    lines.extend(["", "[issues]"])
    if not report.issues:
        lines.append("none")
    for index, finding in enumerate(report.issues, start=1):
        location = finding.path or "."
        lines.append(
            "{:03d}. ERROR {} {}: {}".format(index, finding.code, location, finding.message)
        )
    lines.extend(
        [
            "",
            "result: {} (exit {})".format("FAIL" if report.issues else "PASS", 2 if report.issues else 0),
        ]
    )
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        default=str(Path(__file__).resolve().parent.parent),
        help="Skill package root (default: the script parent's parent directory)",
    )
    args = parser.parse_args(argv)
    report = run_precheck(args.root)
    print(format_report(report))
    return 2 if report.issues else 0


if __name__ == "__main__":
    raise SystemExit(main())
