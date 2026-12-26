from __future__ import annotations

import difflib
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from pr_review_agent.models import GitHubChangedFile, Snapshot
from pr_review_agent.policy import CoverageStatus

if TYPE_CHECKING:
    from pr_review_agent.config import Settings

HunkOutcome = Literal["pending", "reviewed", "reused", "deferred", "failed", "excluded"]
ManifestFileStatus = Literal[
    "eligible",
    "deferred",
    "excluded",
    "unsupported",
    "binary",
    "missing_patch",
]

BINARY_EXTENSIONS = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".ico",
        ".bmp",
        ".tiff",
        ".pdf",
        ".zip",
        ".tar",
        ".gz",
        ".bz2",
        ".xz",
        ".7z",
        ".woff",
        ".woff2",
        ".ttf",
        ".otf",
        ".eot",
        ".mp3",
        ".mp4",
        ".mov",
        ".avi",
        ".wav",
        ".so",
        ".dylib",
        ".dll",
        ".exe",
        ".bin",
        ".pyc",
        ".class",
        ".jar",
        ".wasm",
        ".sqlite",
        ".db",
    }
)

_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$")


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    normalized = pattern.strip().replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    regex_parts: list[str] = ["^"]
    i = 0
    length = len(normalized)
    while i < length:
        ch = normalized[i]
        if ch == "*":
            if i + 1 < length and normalized[i + 1] == "*":
                if i + 2 < length and normalized[i + 2] == "/":
                    regex_parts.append("(?:.*/)?")
                    i += 3
                else:
                    regex_parts.append(".*")
                    i += 2
            else:
                regex_parts.append("[^/]*")
                i += 1
        elif ch == "?":
            regex_parts.append("[^/]")
            i += 1
        elif ch == "[":
            end = normalized.find("]", i + 1)
            if end == -1:
                regex_parts.append(re.escape(ch))
                i += 1
            else:
                content = normalized[i + 1 : end].replace("!", "^", 1)
                regex_parts.append(f"[{content}]")
                i = end + 1
        else:
            regex_parts.append(re.escape(ch))
            i += 1
    regex_parts.append("$")
    return re.compile("".join(regex_parts))


def matches_glob(path: str, pattern: str) -> bool:
    norm_path = path.strip().replace("\\", "/")
    while norm_path.startswith("./"):
        norm_path = norm_path[2:]
    norm_pattern = pattern.strip().replace("\\", "/")
    if not norm_pattern:
        return False
    if "/" not in norm_pattern:
        if _glob_to_regex(norm_pattern).match(norm_path):
            return True
        return _glob_to_regex(norm_pattern).match(Path(norm_path).name) is not None
    return _glob_to_regex(norm_pattern).match(norm_path) is not None


def is_binary_path(path: str) -> bool:
    return Path(path).suffix.lower() in BINARY_EXTENSIONS


def is_binary_content(content: str | bytes | None) -> bool:
    if content is None:
        return False
    if isinstance(content, bytes):
        return b"\x00" in content[:8192]
    return "\x00" in content[:8192]


class DiffLine(BaseModel):
    model_config = ConfigDict(extra="forbid")

    side: Literal["LEFT", "RIGHT"]
    line_no: int = Field(ge=1)
    kind: Literal["add", "del", "context"]
    content: str


class Hunk(BaseModel):
    model_config = ConfigDict(extra="forbid")

    hunk_id: str
    path: str
    old_start: int = Field(ge=0)
    old_count: int = Field(ge=0)
    new_start: int = Field(ge=0)
    new_count: int = Field(ge=0)
    header: str
    raw: str
    added_lines: list[int] = Field(default_factory=list)
    deleted_lines: list[int] = Field(default_factory=list)
    context_lines: list[int] = Field(default_factory=list)
    lines: list[DiffLine] = Field(default_factory=list)


class DiffChunk(BaseModel):
    model_config = ConfigDict(extra="forbid")

    chunk_id: str
    path: str
    hunk_ids: list[str]
    patch: str
    head_context: str = ""
    base_context: str = ""
    oversized: bool = False


class ManifestFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str
    previous_path: str | None = None
    change_status: str
    status: ManifestFileStatus
    reason: str = ""
    additions: int = 0
    deletions: int = 0
    changes: int = 0
    size_bytes: int | None = None
    patch: str = ""
    hunks: list[Hunk] = Field(default_factory=list)
    hunk_outcomes: dict[str, HunkOutcome] = Field(default_factory=dict)


class ReviewManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    snapshot: Snapshot
    observed_file_count: int | None = None
    api_truncated: bool = False
    snapshot_consistent: bool = True
    files: list[ManifestFile] = Field(default_factory=list)

    def deferred_paths(self) -> list[str]:
        return [item.path for item in self.files if item.status == "deferred"]

    def missing_patch_paths(self) -> list[str]:
        return [item.path for item in self.files if item.status == "missing_patch"]

    def failed_paths(self) -> list[str]:
        return [
            item.path
            for item in self.files
            if item.status == "eligible" and any(v == "failed" for v in item.hunk_outcomes.values())
        ]

    def eligible_files(self) -> list[ManifestFile]:
        return [item for item in self.files if item.status == "eligible"]

    def set_hunk_outcome(self, path: str, hunk_id: str, outcome: HunkOutcome) -> None:
        for item in self.files:
            if item.path == path and hunk_id in item.hunk_outcomes:
                item.hunk_outcomes[hunk_id] = outcome
                return

    def mark_file_hunks(self, path: str, outcome: HunkOutcome) -> None:
        for item in self.files:
            if item.path == path:
                for hunk_id in list(item.hunk_outcomes):
                    item.hunk_outcomes[hunk_id] = outcome
                return

    def hunk_counts(self) -> dict[str, int]:
        counts = {
            "eligible": 0,
            "reviewed": 0,
            "reused": 0,
            "deferred": 0,
            "failed": 0,
            "excluded": 0,
            "pending": 0,
        }
        for item in self.files:
            if item.status == "excluded":
                counts["excluded"] += max(1, len(item.hunks))
                continue
            if item.status in {"binary", "unsupported"}:
                continue
            if item.status in {"deferred", "missing_patch"}:
                hunk_count = max(1, len(item.hunks))
                counts["eligible"] += hunk_count
                counts["deferred"] += hunk_count
                continue
            if not item.hunks:
                counts["eligible"] += 1
                counts["pending"] += 1
                continue
            for outcome in item.hunk_outcomes.values():
                if outcome == "excluded":
                    counts["excluded"] += 1
                else:
                    counts["eligible"] += 1
                    counts[outcome] += 1
        return counts

    def coverage_status(self) -> CoverageStatus:
        if not self.snapshot_consistent:
            return "partial"
        counts = self.hunk_counts()
        done = counts["reviewed"] + counts["reused"]
        has_gap = (
            self.api_truncated
            or counts["deferred"] > 0
            or counts["failed"] > 0
            or counts["pending"] > 0
            or any(item.status in {"deferred", "missing_patch"} for item in self.files)
        )
        if counts["eligible"] == 0:
            return "partial" if has_gap else "none"
        if done == 0:
            return "partial" if self.api_truncated else "none"
        if has_gap or done < counts["eligible"]:
            return "partial"
        return "complete"


def parse_hunks(patch: str, path: str = "") -> list[Hunk]:
    if not patch:
        return []

    hunks: list[Hunk] = []
    raw_lines = patch.splitlines()
    i = 0
    hunk_index = 0
    while i < len(raw_lines):
        line = raw_lines[i]
        header_match = _HUNK_HEADER_RE.match(line)
        if not header_match:
            i += 1
            continue

        hunk_index += 1
        old_start = int(header_match.group(1))
        old_count = int(header_match.group(2)) if header_match.group(2) is not None else 1
        new_start = int(header_match.group(3))
        new_count = int(header_match.group(4)) if header_match.group(4) is not None else 1
        old_remaining = old_count
        new_remaining = new_count
        old_line = old_start
        new_line = new_start

        hunk_raw: list[str] = [line]
        added: list[int] = []
        deleted: list[int] = []
        context: list[int] = []
        parsed_lines: list[DiffLine] = []

        i += 1
        while i < len(raw_lines):
            body_line = raw_lines[i]
            if _HUNK_HEADER_RE.match(body_line) or body_line.startswith("diff --git "):
                break
            if old_remaining == 0 and new_remaining == 0 and (
                body_line.startswith("+++ ") or body_line.startswith("--- ")
            ):
                break
            if body_line.startswith("\\"):
                hunk_raw.append(body_line)
                i += 1
                continue
            if body_line.startswith("+"):
                added.append(new_line)
                parsed_lines.append(
                    DiffLine(side="RIGHT", line_no=max(1, new_line), kind="add", content=body_line[1:])
                )
                hunk_raw.append(body_line)
                new_line += 1
                new_remaining = max(0, new_remaining - 1)
                i += 1
                continue
            if body_line.startswith("-"):
                deleted.append(old_line)
                parsed_lines.append(
                    DiffLine(side="LEFT", line_no=max(1, old_line), kind="del", content=body_line[1:])
                )
                hunk_raw.append(body_line)
                old_line += 1
                old_remaining = max(0, old_remaining - 1)
                i += 1
                continue
            if body_line.startswith(" ") or body_line == "":
                context.append(new_line)
                parsed_lines.append(
                    DiffLine(
                        side="RIGHT",
                        line_no=max(1, new_line),
                        kind="context",
                        content=body_line[1:] if body_line.startswith(" ") else "",
                    )
                )
                hunk_raw.append(body_line)
                old_line += 1
                new_line += 1
                old_remaining = max(0, old_remaining - 1)
                new_remaining = max(0, new_remaining - 1)
                i += 1
                continue
            break

        hunk_id = f"{path}#h{hunk_index}" if path else f"h{hunk_index}"
        hunks.append(
            Hunk(
                hunk_id=hunk_id,
                path=path,
                old_start=old_start,
                old_count=old_count,
                new_start=new_start,
                new_count=new_count,
                header=line,
                raw="\n".join(hunk_raw),
                added_lines=added,
                deleted_lines=deleted,
                context_lines=context,
                lines=parsed_lines,
            )
        )
    return hunks


def extract_added_lines(patch: str) -> set[int]:
    return {line for hunk in parse_hunks(patch) for line in hunk.added_lines}


def build_unified_diff(path: str, base_content: str, head_content: str) -> str:
    diff_lines = list(
        difflib.unified_diff(
            base_content.splitlines(),
            head_content.splitlines(),
            fromfile=f"a/{path}",
            tofile=f"b/{path}",
            lineterm="",
        )
    )
    return "\n".join(diff_lines)


def _format_numbered_slice(content: str, ranges: list[tuple[int, int]], max_chars: int, padding: int = 8) -> str:
    if not content:
        return ""
    lines = content.splitlines()
    if not lines:
        return ""
    selected: set[int] = set()
    for start, end in ranges:
        lo = max(1, start - padding)
        hi = min(len(lines), max(start, end) + padding)
        selected.update(range(lo, hi + 1))
    if not selected:
        selected.update(range(1, min(len(lines), 40) + 1))
    output: list[str] = []
    used = 0
    for lineno in sorted(selected):
        entry = f"{lineno}: {lines[lineno - 1]}"
        if used + len(entry) + 1 > max_chars and output:
            break
        output.append(entry)
        used += len(entry) + 1
    return "\n".join(output)


def split_file_chunks(
    manifest_file: ManifestFile,
    head_content: str,
    base_content: str,
    *,
    max_patch_chars: int,
    max_context_chars: int,
) -> list[DiffChunk]:
    if not manifest_file.hunks:
        if not manifest_file.patch:
            return []
        return [
            DiffChunk(
                chunk_id=f"{manifest_file.path}#c1",
                path=manifest_file.path,
                hunk_ids=[],
                patch=manifest_file.patch,
                head_context=_format_numbered_slice(head_content, [], max_context_chars),
                base_context=_format_numbered_slice(base_content, [], max_context_chars),
                oversized=len(manifest_file.patch) > max_patch_chars,
            )
        ]

    chunks: list[DiffChunk] = []
    current_hunks: list[Hunk] = []
    current_size = 0

    def flush() -> None:
        nonlocal current_hunks, current_size
        if not current_hunks:
            return
        chunk_idx = len(chunks) + 1
        head_ranges = [(h.new_start, h.new_start + max(0, h.new_count - 1)) for h in current_hunks if h.new_count > 0]
        base_ranges = [(h.old_start, h.old_start + max(0, h.old_count - 1)) for h in current_hunks if h.old_count > 0]
        combined_patch = "\n".join(h.raw for h in current_hunks)
        chunks.append(
            DiffChunk(
                chunk_id=f"{manifest_file.path}#c{chunk_idx}",
                path=manifest_file.path,
                hunk_ids=[h.hunk_id for h in current_hunks],
                patch=combined_patch,
                head_context=_format_numbered_slice(head_content, head_ranges, max_context_chars),
                base_context=_format_numbered_slice(base_content, base_ranges, max_context_chars),
                oversized=len(combined_patch) > max_patch_chars,
            )
        )
        current_hunks = []
        current_size = 0

    for hunk in manifest_file.hunks:
        hunk_len = len(hunk.raw)
        if current_hunks and current_size + hunk_len + 1 > max_patch_chars:
            flush()
        current_hunks.append(hunk)
        current_size += hunk_len + 1
    flush()
    return chunks


def _default_hunk_outcomes(hunks: list[Hunk], status: ManifestFileStatus) -> dict[str, HunkOutcome]:
    outcome: HunkOutcome
    if status == "excluded":
        outcome = "excluded"
    elif status in {"deferred", "missing_patch"}:
        outcome = "deferred"
    else:
        outcome = "pending"
    return {hunk.hunk_id: outcome for hunk in hunks}


def build_manifest(
    snapshot: Snapshot,
    changes: list[GitHubChangedFile],
    settings: Settings,
    *,
    include_paths: set[str] | None = None,
    observed_file_count: int | None = None,
    api_truncated: bool = False,
    snapshot_consistent: bool = True,
    file_contents: dict[str, tuple[str | None, str | None]] | None = None,
    generated_paths: set[str] | None = None,
) -> ReviewManifest:
    manifest_files: list[ManifestFile] = []
    eligible_count = 0
    max_file_bytes = settings.max_file_size_kb * 1024
    file_contents = file_contents or {}
    generated_paths = generated_paths or set()

    for item in changes:
        path = item.filename
        previous_path = item.previous_filename
        head_content, base_content = file_contents.get(path, (None, None))
        size_bytes: int | None = None
        if head_content is not None:
            size_bytes = len(head_content.encode("utf-8"))
        elif base_content is not None and item.status == "removed":
            size_bytes = len(base_content.encode("utf-8"))

        patch = item.patch or ""
        if not patch and head_content is not None and base_content is not None and not is_binary_content(head_content) and not is_binary_content(base_content):
            patch = build_unified_diff(path, base_content, head_content)
        hunks = parse_hunks(patch, path=path)

        status: ManifestFileStatus
        reason = ""

        if include_paths is not None and path not in include_paths:
            status = "excluded"
            reason = "outside incremental scope"
        elif is_binary_path(path) or is_binary_content(head_content) or is_binary_content(base_content):
            status = "binary"
            reason = "binary file"
        elif settings.include_patterns and not any(matches_glob(path, p) for p in settings.include_patterns):
            status = "excluded"
            reason = "does not match include_patterns"
        elif any(matches_glob(path, p) for p in settings.exclude_patterns):
            status = "excluded"
            reason = "matches exclude_patterns"
        elif path in generated_paths:
            status = "excluded"
            reason = "generated or minified file"
        elif Path(path).suffix.lower() not in settings.reviewable_extensions:
            status = "unsupported"
            reason = f"unsupported extension: {Path(path).suffix.lower() or 'none'}"
        elif not patch and item.status != "renamed":
            status = "missing_patch"
            reason = "diff patch unavailable from provider"
        elif size_bytes is not None and size_bytes > max_file_bytes:
            status = "deferred"
            reason = f"file size {size_bytes} bytes exceeds limit {max_file_bytes}"
        elif eligible_count >= settings.max_files_to_review:
            status = "deferred"
            reason = f"exceeds max_files_to_review ({settings.max_files_to_review})"
        elif not patch and item.status == "renamed":
            # Pure rename with no line diff: still reviewable as metadata/import impact check if needed,
            # or eligible with zero hunks (counted in manifest).
            eligible_count += 1
            status = "eligible"
            reason = "pure rename without content diff"
        else:
            eligible_count += 1
            status = "eligible"

        manifest_files.append(
            ManifestFile(
                path=path,
                previous_path=previous_path,
                change_status=item.status,
                status=status,
                reason=reason,
                additions=item.additions,
                deletions=item.deletions,
                changes=item.changes,
                size_bytes=size_bytes,
                patch=patch,
                hunks=hunks,
                hunk_outcomes=_default_hunk_outcomes(hunks, status),
            )
        )

    effective_observed = observed_file_count if observed_file_count is not None else len(changes)
    truncated = api_truncated or (observed_file_count is not None and len(changes) < observed_file_count)
    return ReviewManifest(
        snapshot=snapshot,
        observed_file_count=effective_observed,
        api_truncated=truncated,
        snapshot_consistent=snapshot_consistent,
        files=manifest_files,
    )
