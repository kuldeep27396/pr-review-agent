from __future__ import annotations

import ast
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from pr_review_agent.harness import EvidenceRef, SharedRunBudget
from pr_review_agent.models import Snapshot
from pr_review_agent.source import ScopedSourceReader, SourceSlice, Symbol


class ContextBundle(BaseModel):
    model_config = ConfigDict(extra="forbid")

    snapshot_head_sha: str
    slices: list[SourceSlice] = Field(default_factory=list)
    evidence_refs: list[EvidenceRef] = Field(default_factory=list)
    unresolved_references: list[str] = Field(default_factory=list)
    truncated: bool = False
    has_interface_change: bool = False
    has_caller_impact: bool = False
    has_test_changes: bool = False


class Impact(BaseModel):
    model_config = ConfigDict(extra="forbid")

    changed_symbols: list[Symbol] = Field(default_factory=list)
    removed_symbols: list[Symbol] = Field(default_factory=list)
    affected_caller_paths: list[str] = Field(default_factory=list)
    related_test_paths: list[str] = Field(default_factory=list)
    has_interface_change: bool = False
    has_return_change: bool = False
    has_test_changes: bool = False
    has_behavior_change: bool = False


def detect_behavior_change(
    path: str,
    base_source: str | None,
    head_source: str | None,
    patch: str = "",
) -> bool:
    """Return False for comment/whitespace-only Python edits; conservatively True otherwise."""
    if path.endswith(".py") and base_source is not None and head_source is not None:
        try:
            base_tree = ast.parse(base_source)
            head_tree = ast.parse(head_source)
            return ast.dump(base_tree, include_attributes=False) != ast.dump(head_tree, include_attributes=False)
        except SyntaxError:
            pass
    for line in (patch or "").splitlines():
        if line.startswith(("+++", "---", "@@")):
            continue
        if line.startswith(("+", "-")) and line[1:].strip():
            return True
    return False


def detect_changed_symbols(
    path: str,
    base_source: str | None,
    head_source: str | None,
) -> tuple[list[Symbol], list[Symbol], bool]:
    """Compare Python AST definitions between base and head to detect modified/removed symbols and return changes."""
    if not path.endswith(".py"):
        return [], [], False

    def _extract(src: str | None) -> dict[str, tuple[Symbol, str]]:
        if not src:
            return {}
        try:
            tree = ast.parse(src)
        except SyntaxError:
            return {}
        out: dict[str, tuple[Symbol, str]] = {}
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                ret = ast.unparse(node.returns) if node.returns else ""
                sig = f"({','.join(a.arg for a in node.args.args)})->{ret}"
                returns = "|".join(
                    ast.unparse(sub.value) if sub.value is not None else "None"
                    for sub in ast.walk(node)
                    if isinstance(sub, ast.Return)
                )
                sym = Symbol(
                    name=node.name,
                    kind="function",
                    path=path,
                    start_line=node.lineno,
                    end_line=getattr(node, "end_lineno", node.lineno),
                    return_annotation=ret,
                )
                out[node.name] = (sym, f"{sig}:{returns}")
        return out

    base_map = _extract(base_source)
    head_map = _extract(head_source)
    changed: list[Symbol] = []
    removed: list[Symbol] = []
    has_interface_change = False

    for name, (sym, head_sig) in head_map.items():
        if name not in base_map:
            changed.append(sym.model_copy(update={"signature_changed": True}))
            has_interface_change = True
        else:
            _, base_sig = base_map[name]
            if base_sig != head_sig:
                changed.append(sym.model_copy(update={"signature_changed": True}))
                has_interface_change = True

    for name, (sym, _) in base_map.items():
        if name not in head_map:
            removed.append(sym.model_copy(update={"removed": True, "signature_changed": True}))
            has_interface_change = True

    return changed, removed, has_interface_change


def plan_context(
    snapshot: Snapshot,
    changed_symbols: list[Symbol],
    budget_max_chars: int = 24000,
    *,
    reader: ScopedSourceReader,
    open_blockers: list[SourceSlice] | None = None,
) -> ContextBundle:
    """Gather and rank changed definitions, old implementations, callers, and related tests."""
    slices: list[SourceSlice] = []
    unresolved: list[str] = []
    truncated = False
    has_interface_change = any(s.signature_changed or s.removed for s in changed_symbols)
    has_caller_impact = False
    has_test_changes = any("test" in s.path.lower() for s in changed_symbols)

    # Priority 0: open blockers always preserved first.
    if open_blockers:
        for b in open_blockers:
            slices.append(b.model_copy(update={"priority": 0, "relationship": "open_blocker"}))

    for sym in changed_symbols:
        # Changed definition at head (or old implementation if removed).
        if not sym.removed and snapshot.head_sha:
            try:
                head_slice = reader.read_lines(snapshot.head_sha, sym.path, max(1, sym.start_line - 2), sym.end_line + 2)
                if head_slice:
                    slices.append(head_slice.model_copy(update={"relationship": "changed_definition", "priority": 1}))
            except PermissionError:
                unresolved.append(f"excluded_or_forbidden:{sym.path}")

        base_sha = snapshot.merge_base_sha or snapshot.base_sha
        if base_sha:
            try:
                base_slice = reader.read_lines(base_sha, sym.path, max(1, sym.start_line - 2), sym.end_line + 2)
                if base_slice:
                    slices.append(base_slice.model_copy(update={"relationship": "old_implementation", "priority": 2}))
            except PermissionError:
                pass

        # Direct callers at head.
        if snapshot.head_sha:
            callers, unres = reader.find_callers(snapshot.head_sha, sym.name, defining_path=sym.path)
            unresolved.extend(unres)
            if callers:
                has_caller_impact = True
            for hit in callers:
                ref = hit.evidence_ref
                caller_slice = reader.read_lines(ref.commit_sha, ref.path, max(1, ref.start_line - 3), ref.end_line + 3)
                if caller_slice:
                    slices.append(caller_slice.model_copy(update={"relationship": "caller", "priority": 2}))

            # Related tests.
            tests = reader.find_related_tests(snapshot.head_sha, sym.path, [sym.name])
            for hit in tests:
                ref = hit.evidence_ref
                t_slice = reader.read_lines(ref.commit_sha, ref.path, ref.start_line, ref.end_line)
                if t_slice:
                    slices.append(t_slice.model_copy(update={"relationship": "related_test", "priority": 3}))

    # Rank and deduplicate slices within character budget.
    slices.sort(key=lambda s: (s.priority, s.evidence_ref.path, s.evidence_ref.start_line))
    kept: list[SourceSlice] = []
    seen: set[tuple[str, str, int, int]] = set()
    used_chars = 0
    for sl in slices:
        key = (sl.evidence_ref.commit_sha, sl.evidence_ref.path, sl.evidence_ref.start_line, sl.evidence_ref.end_line)
        if key in seen:
            continue
        seen.add(key)
        cost = len(sl.numbered_text)
        if used_chars + cost > budget_max_chars and kept:
            truncated = True
            continue
        kept.append(sl)
        used_chars += cost

    return ContextBundle(
        snapshot_head_sha=snapshot.head_sha,
        slices=kept,
        evidence_refs=[s.evidence_ref for s in kept],
        unresolved_references=sorted(set(unresolved)),
        truncated=truncated,
        has_interface_change=has_interface_change,
        has_caller_impact=has_caller_impact,
        has_test_changes=has_test_changes,
    )
