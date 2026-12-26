from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from pr_review_agent.diff import matches_glob
from pr_review_agent.harness import EvidenceRef, sha256_digest
from pr_review_agent.models import Snapshot

TOOL_VERSION = "source-v1"


class Symbol(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    kind: Literal["function", "class", "method", "variable", "unknown"] = "function"
    path: str
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    return_annotation: str = ""
    signature_changed: bool = False
    removed: bool = False
    language: str = "python"


class SourceSlice(BaseModel):
    model_config = ConfigDict(extra="forbid")

    evidence_ref: EvidenceRef
    numbered_text: str
    relationship: Literal["changed_definition", "old_implementation", "caller", "re_export", "related_test", "reference", "open_blocker"]
    priority: int = 1
    truncated: bool = False


class SearchHit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    evidence_ref: EvidenceRef
    snippet: str
    uncertain: bool = False
    reason: str = ""


class ScopedSourceError(PermissionError):
    """Raised when a tool attempts to access a revision or path outside the authorized snapshot."""


class ScopedSourceReader:
    """Read-only, snapshot-bound source access enforcing allowed revisions, paths, bytes, and result caps."""

    def __init__(
        self,
        snapshot: Snapshot,
        files_by_revision: dict[str, dict[str, str]],
        *,
        exclude_patterns: tuple[str, ...] = (),
        max_bytes: int = 16000,
        max_results: int = 20,
    ) -> None:
        self.snapshot = snapshot
        self._files = files_by_revision
        self.exclude_patterns = exclude_patterns
        self.max_bytes = max_bytes
        self.max_results = max_results
        self.allowed_revisions = {
            rev for rev in (snapshot.base_sha, snapshot.merge_base_sha, snapshot.head_sha) if rev
        }
        self._symbol_cache: dict[tuple[Any, ...], list[Symbol]] = {}

    def _authorize(self, commit_sha: str, path: str | None = None) -> dict[str, str]:
        if commit_sha not in self.allowed_revisions:
            raise ScopedSourceError(f"revision {commit_sha!r} is outside allowed snapshot")
        if path is not None:
            norm = path.strip().replace("\\", "/")
            if norm.startswith("/") or ".." in Path(norm).parts:
                raise ScopedSourceError(f"path {path!r} escapes repository root")
            if any(matches_glob(norm, pat) for pat in self.exclude_patterns):
                raise ScopedSourceError(f"path {path!r} excluded by policy")
        return self._files.get(commit_sha, {})

    def _iter_allowed_files(self, commit_sha: str) -> list[tuple[str, str]]:
        rev_map = self._authorize(commit_sha)
        items: list[tuple[str, str]] = []
        for path, text in sorted(rev_map.items()):
            norm = path.strip().replace("\\", "/")
            if norm.startswith("/") or ".." in Path(norm).parts:
                continue
            if any(matches_glob(norm, pat) for pat in self.exclude_patterns):
                continue
            items.append((norm, text))
        return items

    def read_lines(self, commit_sha: str, path: str, start_line: int, end_line: int) -> SourceSlice | None:
        rev_map = self._authorize(commit_sha, path)
        norm = path.strip().replace("\\", "/")
        text = rev_map.get(norm)
        if text is None:
            return None
        lines = text.splitlines()
        if not lines:
            return None
        lo = max(1, start_line)
        hi = min(len(lines), max(lo, end_line))
        numbered: list[str] = []
        used = 0
        truncated = False
        actual_end = lo
        for lineno in range(lo, hi + 1):
            entry = f"{lineno}: {lines[lineno - 1]}"
            if used + len(entry) + 1 > self.max_bytes and numbered:
                truncated = True
                break
            numbered.append(entry)
            used += len(entry) + 1
            actual_end = lineno
        ref = EvidenceRef(
            repository_id=str(self.snapshot.scope.repository_id),
            commit_sha=commit_sha,
            path=norm,
            start_line=lo,
            end_line=actual_end,
            quote=lines[lo - 1].strip() if lo <= len(lines) else "",
            content_digest=sha256_digest(text),
        )
        return SourceSlice(
            evidence_ref=ref,
            numbered_text="\n".join(numbered),
            relationship="changed_definition",
            truncated=truncated,
        )

    def get_diff(self, path: str, diffs_by_path: dict[str, str]) -> str:
        self._authorize(self.snapshot.head_sha, path)
        norm = path.strip().replace("\\", "/")
        return diffs_by_path.get(norm, "")[: self.max_bytes]

    def _python_symbols(self, commit_sha: str, path: str, text: str) -> list[Symbol]:
        cache_key = (
            self.snapshot.scope.installation_id,
            str(self.snapshot.scope.repository_id),
            sha256_digest(text),
            TOOL_VERSION,
        )
        if cache_key in self._symbol_cache:
            return self._symbol_cache[cache_key]
        symbols: list[Symbol] = []
        try:
            tree = ast.parse(text)
        except SyntaxError:
            return symbols
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                ret = ast.unparse(node.returns) if node.returns else ""
                symbols.append(
                    Symbol(
                        name=node.name,
                        kind="function",
                        path=path,
                        start_line=node.lineno,
                        end_line=getattr(node, "end_lineno", node.lineno),
                        return_annotation=ret,
                        language="python",
                    )
                )
            elif isinstance(node, ast.ClassDef):
                symbols.append(
                    Symbol(
                        name=node.name,
                        kind="class",
                        path=path,
                        start_line=node.lineno,
                        end_line=getattr(node, "end_lineno", node.lineno),
                        language="python",
                    )
                )
        self._symbol_cache[cache_key] = symbols
        return symbols

    def find_definition(self, commit_sha: str, symbol_name: str) -> list[SearchHit]:
        hits: list[SearchHit] = []
        for path, text in self._iter_allowed_files(commit_sha):
            if path.endswith(".py"):
                for sym in self._python_symbols(commit_sha, path, text):
                    if sym.name == symbol_name:
                        lines = text.splitlines()
                        hits.append(
                            SearchHit(
                                evidence_ref=EvidenceRef(
                                    repository_id=str(self.snapshot.scope.repository_id),
                                    commit_sha=commit_sha,
                                    path=path,
                                    start_line=sym.start_line,
                                    end_line=sym.end_line,
                                    quote=lines[sym.start_line - 1].strip() if sym.start_line <= len(lines) else "",
                                    content_digest=sha256_digest(text),
                                ),
                                snippet=lines[sym.start_line - 1] if sym.start_line <= len(lines) else "",
                            )
                        )
            else:
                pattern = re.compile(rf"\b(def|function|func|class|fn)\s+{re.escape(symbol_name)}\b")
                for idx, line in enumerate(text.splitlines(), start=1):
                    if pattern.search(line):
                        hits.append(
                            SearchHit(
                                evidence_ref=EvidenceRef(
                                    repository_id=str(self.snapshot.scope.repository_id),
                                    commit_sha=commit_sha,
                                    path=path,
                                    start_line=idx,
                                    end_line=idx,
                                    quote=line.strip(),
                                    content_digest=sha256_digest(text),
                                ),
                                snippet=line,
                                uncertain=True,
                                reason="lexical search for non-Python language",
                            )
                        )
            if len(hits) >= self.max_results:
                break
        return hits[: self.max_results]

    def find_references(self, commit_sha: str, symbol_name: str) -> list[SearchHit]:
        hits: list[SearchHit] = []
        pattern = re.compile(rf"\b{re.escape(symbol_name)}\b")
        for path, text in self._iter_allowed_files(commit_sha):
            for idx, line in enumerate(text.splitlines(), start=1):
                if not pattern.search(line):
                    continue
                uncertain = not path.endswith(".py") or bool(re.search(r"\bgetattr\s*\(", line))
                hits.append(
                    SearchHit(
                        evidence_ref=EvidenceRef(
                            repository_id=str(self.snapshot.scope.repository_id),
                            commit_sha=commit_sha,
                            path=path,
                            start_line=idx,
                            end_line=idx,
                            quote=line.strip(),
                            content_digest=sha256_digest(text),
                        ),
                        snippet=line,
                        uncertain=uncertain,
                        reason="dynamic/non-Python reference" if uncertain else "",
                    )
                )
                if len(hits) >= self.max_results:
                    return hits
        return hits

    def find_callers(self, commit_sha: str, symbol_name: str, *, defining_path: str | None = None) -> tuple[list[SearchHit], list[str]]:
        """Find direct callers (including re-exported imports) and report unresolved imports."""
        hits: list[SearchHit] = []
        unresolved: list[str] = []
        def_module = Path(defining_path).stem if defining_path else ""
        reexport_modules: set[str] = {def_module} if def_module else set()

        files = self._iter_allowed_files(commit_sha)
        # First pass: discover re-exports in Python __init__.py or wrapper modules.
        for path, text in files:
            if not path.endswith(".py"):
                continue
            try:
                tree = ast.parse(text)
            except SyntaxError:
                unresolved.append(f"syntax_error:{path}")
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    imported_names = [alias.name for alias in node.names]
                    if symbol_name in imported_names or "*" in imported_names:
                        if node.module and def_module and node.module.endswith(def_module):
                            reexport_modules.add(Path(path).stem)

        # Second pass: find AST Call nodes targeting symbol_name (or aliased imports).
        for path, text in files:
            if path.endswith(".py"):
                try:
                    tree = ast.parse(text)
                except SyntaxError:
                    continue
                lines = text.splitlines()
                aliases: set[str] = {symbol_name}
                for node in ast.walk(tree):
                    if isinstance(node, ast.ImportFrom):
                        for alias in node.names:
                            if alias.name == symbol_name:
                                aliases.add(alias.asname or alias.name)
                            elif alias.name == "*" and node.module and not any(
                                Path(fp).stem == node.module.split(".")[-1] for fp, _ in files
                            ):
                                unresolved.append(f"unresolved_import:{path}:{node.module}")
                for node in ast.walk(tree):
                    if isinstance(node, ast.Call):
                        called_name = ""
                        if isinstance(node.func, ast.Name):
                            called_name = node.func.id
                        elif isinstance(node.func, ast.Attribute):
                            called_name = node.func.attr
                        if called_name in aliases:
                            if defining_path and path == defining_path and node.lineno <= len(lines) and lines[node.lineno - 1].lstrip().startswith("def "):
                                continue
                            line_text = lines[node.lineno - 1] if node.lineno <= len(lines) else ""
                            hits.append(
                                SearchHit(
                                    evidence_ref=EvidenceRef(
                                        repository_id=str(self.snapshot.scope.repository_id),
                                        commit_sha=commit_sha,
                                        path=path,
                                        start_line=node.lineno,
                                        end_line=getattr(node, "end_lineno", node.lineno),
                                        quote=line_text.strip(),
                                        content_digest=sha256_digest(text),
                                    ),
                                    snippet=line_text,
                                )
                            )
                            if len(hits) >= self.max_results:
                                return hits, unresolved
            else:
                pattern = re.compile(rf"\b{re.escape(symbol_name)}\s*\(")
                for idx, line in enumerate(text.splitlines(), start=1):
                    if pattern.search(line):
                        hits.append(
                            SearchHit(
                                evidence_ref=EvidenceRef(
                                    repository_id=str(self.snapshot.scope.repository_id),
                                    commit_sha=commit_sha,
                                    path=path,
                                    start_line=idx,
                                    end_line=idx,
                                    quote=line.strip(),
                                    content_digest=sha256_digest(text),
                                ),
                                snippet=line,
                                uncertain=True,
                                reason="lexical call match for non-Python language",
                            )
                        )
                        if len(hits) >= self.max_results:
                            return hits, unresolved
        return hits, unresolved

    def find_related_tests(self, commit_sha: str, path: str, symbol_names: list[str]) -> list[SearchHit]:
        stem = Path(path).stem
        hits: list[SearchHit] = []
        for candidate_path, text in self._iter_allowed_files(commit_sha):
            lower = candidate_path.lower()
            is_test = "test" in Path(lower).name or lower.startswith("tests/") or "/tests/" in lower
            if not is_test:
                continue
            if stem in lower or any(re.search(rf"\b{re.escape(sym)}\b", text) for sym in symbol_names if sym):
                lines = text.splitlines()
                end_line = min(len(lines), 40) if lines else 1
                hits.append(
                    SearchHit(
                        evidence_ref=EvidenceRef(
                            repository_id=str(self.snapshot.scope.repository_id),
                            commit_sha=commit_sha,
                            path=candidate_path,
                            start_line=1,
                            end_line=max(1, end_line),
                            quote=lines[0].strip() if lines else "",
                            content_digest=sha256_digest(text),
                        ),
                        snippet=lines[0] if lines else "",
                    )
                )
                if len(hits) >= self.max_results:
                    break
        return hits
