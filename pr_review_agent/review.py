from __future__ import annotations

import asyncio
import json
import re
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from pr_review_agent.config import Settings
from pr_review_agent.diff import (
    DiffChunk,
    ManifestFile,
    ReviewManifest,
    extract_added_lines as _diff_extract_added_lines,
    parse_hunks,
    split_file_chunks,
)
from pr_review_agent.models import (
    ChangedFile,
    FileReview,
    LLMReviewResponse,
    PullRequestContext,
    ReviewComment,
    ReviewCommentContext,
    ReviewIssue,
    ReviewOutput,
)
from pr_review_agent.policy import Decision, ReviewFacts, decide

if TYPE_CHECKING:
    from pr_review_agent.llm import LLMClient


class InvalidReviewOutputError(ValueError):
    """Raised when a model response cannot be parsed into a valid structured review."""


REVIEW_SYSTEM_PROMPT = """
You are an expert code reviewer.
Focus on correctness, security, performance, maintainability, and regression risk.
Ignore minor style feedback unless it materially affects readability or correctness.
Return valid JSON only.
""".strip()

SUMMARY_SYSTEM_PROMPT = """
You summarize pull request reviews for GitHub.
Be factual, concise, and action-oriented.
Do not declare a PR ready to merge or override the computed review decision.
Return concise markdown bullets only.
""".strip()


class ReviewService:
    def __init__(self, settings: Settings, llm_client: LLMClient, logger: Any) -> None:
        self.settings = settings
        self.llm_client = llm_client
        self.logger = logger

    async def review_pull_request(
        self,
        files: list[ChangedFile],
        pull_request: PullRequestContext,
        *,
        manifest: ReviewManifest | None = None,
    ) -> ReviewOutput | None:
        deferred_paths = manifest.deferred_paths() if manifest else []
        missing_patch_paths = manifest.missing_patch_paths() if manifest else []

        if not files:
            coverage_override = manifest.coverage_status() if manifest else None
            missing_source_count = len(missing_patch_paths)
            if manifest and (not manifest.snapshot_consistent or manifest.api_truncated):
                missing_source_count += 1
            facts = ReviewFacts(
                eligible_count=0,
                completed_count=0,
                missing_source_count=missing_source_count,
                coverage_override=coverage_override,
                publication_mode=self.settings.publication_mode,
                post_review_summary=self.settings.post_review_summary,
            )
            decision = decide(facts)
            gap_lines = ["- No eligible files were submitted for review."]
            if deferred_paths:
                gap_lines.append(f"- Deferred files not reviewed: {', '.join(f'`{p}`' for p in deferred_paths[:10])}.")
            if missing_patch_paths:
                gap_lines.append(f"- Files missing diff patches: {', '.join(f'`{p}`' for p in missing_patch_paths[:10])}.")
            if manifest and not manifest.snapshot_consistent:
                gap_lines.append("- PR snapshot changed during file retrieval; mixed revisions were discarded.")
            if manifest and manifest.api_truncated:
                gap_lines.append("- File list from GitHub appears truncated.")
            body = self._compose_structured_summary(
                decision=decision,
                executive_summary="\n".join(gap_lines),
                analyses=[],
                overflow_issues=[],
                comments=[],
                manifest=manifest,
            )
            return ReviewOutput(
                event=decision.github_event,
                body=body,
                comments=[],
                analyses=[],
                coverage=decision.coverage,
                recommendation=decision.recommendation,
                reasons=decision.reasons,
                deferred_paths=deferred_paths,
                missing_patch_paths=missing_patch_paths,
            )

        semaphore = asyncio.Semaphore(self.settings.request_parallelism)

        async def review_file(file: ChangedFile) -> FileReview:
            async with semaphore:
                try:
                    return await self._review_file(file, pull_request)
                except InvalidReviewOutputError:
                    self.logger.warning("File review produced invalid structured output path=%s", file.path)
                    return FileReview(
                        path=file.path,
                        assessment="COMMENT",
                        summary="Automated analysis failed due to invalid structured model output.",
                        issues=[],
                        patch=file.patch,
                        errored=True,
                        error_reason="invalid_output",
                    )
                except Exception:
                    self.logger.exception("File review failed path=%s", file.path)
                    return FileReview(
                        path=file.path,
                        assessment="COMMENT",
                        summary="Automated analysis failed due to an upstream provider error.",
                        issues=[],
                        patch=file.patch,
                        errored=True,
                        error_reason="provider_error",
                    )

        analyses = list(await asyncio.gather(*(review_file(file) for file in files)))
        if manifest is not None:
            for analysis in analyses:
                if analysis.errored:
                    manifest.mark_file_hunks(analysis.path, "failed")
                elif analysis.skipped:
                    manifest.mark_file_hunks(analysis.path, "excluded")
                else:
                    manifest.mark_file_hunks(analysis.path, "reviewed")

        completed_analyses = [analysis for analysis in analyses if not analysis.skipped and not analysis.errored]
        failed_analyses = [analysis for analysis in analyses if analysis.errored]
        skipped_analyses = [analysis for analysis in analyses if analysis.skipped]

        all_issues = [issue for analysis in completed_analyses for issue in analysis.issues]
        has_high_or_critical = any(issue.severity in {"high", "critical"} for issue in all_issues)
        missing_source_count = len(missing_patch_paths) + sum(
            1 for a in failed_analyses if a.error_reason == "missing_patch"
        )
        if manifest is not None:
            if not manifest.snapshot_consistent or manifest.api_truncated:
                missing_source_count += 1
            coverage_override = manifest.coverage_status()
            manifest_counts = manifest.hunk_counts()
            deferred_count = manifest_counts["deferred"]
        else:
            coverage_override = None
            deferred_count = 0

        facts = ReviewFacts(
            eligible_count=len(files) + len(deferred_paths) + len(missing_patch_paths),
            completed_count=len(completed_analyses),
            failed_count=len(failed_analyses) + (1 if deferred_count > 0 else 0),
            skipped_required_count=len(skipped_analyses),
            missing_source_count=missing_source_count,
            coverage_override=coverage_override,
            has_open_finding=bool(all_issues),
            open_high_or_critical_unverified=has_high_or_critical,
            publication_mode=self.settings.publication_mode,
            post_review_summary=self.settings.post_review_summary,
        )
        decision = decide(facts)

        comments, overflow_issues = self._build_inline_comments(completed_analyses)
        summary = await self._build_summary(
            decision=decision,
            analyses=analyses,
            completed_analyses=completed_analyses,
            failed_analyses=failed_analyses,
            skipped_analyses=skipped_analyses,
            pull_request=pull_request,
            overflow_issues=overflow_issues,
            comments=comments,
            manifest=manifest,
        )
        return ReviewOutput(
            event=decision.github_event,
            body=summary,
            comments=comments,
            analyses=analyses,
            coverage=decision.coverage,
            recommendation=decision.recommendation,
            reasons=decision.reasons,
            deferred_paths=deferred_paths,
            missing_patch_paths=missing_patch_paths,
        )

    async def _review_file(self, file: ChangedFile, pull_request: PullRequestContext) -> FileReview:
        if not file.patch and file.status != "renamed":
            return FileReview(
                path=file.path,
                assessment="COMMENT",
                summary="Diff patch unavailable; manual inspection required.",
                issues=[],
                patch="",
                errored=True,
                error_reason="missing_patch",
            )

        if self._should_skip_simple_change(file):
            return FileReview(
                path=file.path,
                assessment="COMMENT",
                summary="Skipped comment-only or whitespace-only change",
                skipped=True,
                skip_reason="comment_or_whitespace_only",
                patch=file.patch,
            )

        hunks = parse_hunks(file.patch, path=file.path)
        if hunks:
            mf = ManifestFile(
                path=file.path,
                previous_path=file.previous_path,
                change_status=file.status,
                status="eligible",
                additions=file.additions,
                deletions=file.deletions,
                changes=file.additions + file.deletions,
                size_bytes=file.size_bytes,
                patch=file.patch,
                hunks=hunks,
            )
            chunks = split_file_chunks(
                mf,
                head_content=file.content,
                base_content=file.base_content,
                max_patch_chars=self.settings.max_patch_chars,
                max_context_chars=self.settings.max_file_context_chars,
            )
        else:
            chunks = []

        if len(chunks) <= 1:
            return await self._review_chunk(file, pull_request, chunks[0] if chunks else None)

        chunk_reviews: list[FileReview] = []
        for chunk in chunks:
            chunk_reviews.append(await self._review_chunk(file, pull_request, chunk))

        merged_issues: list[ReviewIssue] = []
        seen_keys: set[tuple[int, str]] = set()
        for rev in chunk_reviews:
            for issue in rev.issues:
                key = (issue.line, issue.message)
                if key not in seen_keys:
                    seen_keys.add(key)
                    merged_issues.append(issue)

        assessment = "COMMENT"
        if any(r.assessment == "REQUEST_CHANGES" for r in chunk_reviews):
            assessment = "REQUEST_CHANGES"
        elif all(r.assessment == "APPROVE" for r in chunk_reviews):
            assessment = "APPROVE"

        summaries = [r.summary for r in chunk_reviews if r.summary]
        return FileReview(
            path=file.path,
            assessment=assessment,
            summary=" ".join(summaries[:3]) or "Reviewed across multiple chunks.",
            issues=merged_issues,
            patch=file.patch,
        )

    async def _review_chunk(
        self,
        file: ChangedFile,
        pull_request: PullRequestContext,
        chunk: DiffChunk | None,
    ) -> FileReview:
        prompt = self._build_review_prompt(file, pull_request, chunk=chunk)
        messages = [
            {"role": "system", "content": REVIEW_SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ]
        content = await self.llm_client.chat(
            messages=messages,
            model=self.settings.review_model,
            fallback_model=self.settings.resolved_fallback_review_model,
            max_tokens=1200,
        )
        try:
            return self._parse_review_response(content, file)
        except InvalidReviewOutputError as exc:
            self.logger.warning("Retrying invalid review output once path=%s error=%s", file.path, exc)
            repair_messages = [
                *messages,
                {
                    "role": "user",
                    "content": (
                        "Your previous response did not match the required JSON schema. "
                        f"Validation issue: {exc}. "
                        "Return ONLY a single valid JSON object with required fields "
                        "assessment (APPROVE|COMMENT|REQUEST_CHANGES), nonblank summary, "
                        "and issues (each with integer line >= 1, valid type and severity, nonblank message, suggestion). "
                        "REQUEST_CHANGES requires at least one issue; APPROVE requires zero issues."
                    ),
                },
            ]
            repaired = await self.llm_client.chat(
                messages=repair_messages,
                model=self.settings.review_model,
                fallback_model=self.settings.resolved_fallback_review_model,
                max_tokens=1200,
            )
            return self._parse_review_response(repaired, file)

    def _build_review_prompt(
        self,
        file: ChangedFile,
        pull_request: PullRequestContext,
        *,
        chunk: DiffChunk | None = None,
    ) -> str:
        patch_text = chunk.patch if chunk is not None else file.patch
        head_context = (
            chunk.head_context if chunk is not None and chunk.head_context else file.content[: self.settings.max_file_context_chars]
        )
        base_context = chunk.base_context if chunk is not None else file.base_content[: self.settings.max_file_context_chars]
        previous_line = f"Previous path: {file.previous_path}\n" if file.previous_path else ""
        base_section = (
            f"\nPrevious file content (base revision, numbered):\n```text\n{base_context}\n```\n"
            if base_context and file.status in {"removed", "renamed"}
            else ""
        )
        return f"""
Review this pull request change.

PR title: {pull_request.title}
PR description:
{pull_request.body or "No description provided"}

File: {file.path}
{previous_line}Status: {file.status}
Additions: {file.additions}
Deletions: {file.deletions}

Rules:
- Focus on the changed code, not the entire repository.
- For modified files, only report inline issues on added lines in the diff.
- For removed files, check whether deleted logic or guards break callers or contracts.
- Avoid low-value praise and cosmetic comments.
- Reason through correctness, failure paths, regressions, and test impact before deciding there is no issue.
- If the change is safe, explain why briefly in the file summary.
- Report at most 3 meaningful issues.

Unified diff:
```diff
{patch_text or "Patch unavailable"}
```

Current file content:
```text
{head_context or "Content unavailable"}
```
{base_section}
Return JSON using this schema:
{{
  "assessment": "APPROVE|COMMENT|REQUEST_CHANGES",
  "summary": "short summary",
  "issues": [
    {{
      "line": 12,
      "type": "bug|security|performance|maintainability|best-practice",
      "severity": "critical|high|medium|low",
      "message": "issue description",
      "suggestion": "specific fix"
    }}
  ]
}}
""".strip()

    def _parse_review_response(self, response_text: str, file: ChangedFile) -> FileReview:
        raw_json = self._extract_json_block(response_text)
        if raw_json is None:
            raise InvalidReviewOutputError("response did not contain a complete JSON object")

        try:
            decoded = json.loads(raw_json)
        except json.JSONDecodeError as exc:
            raise InvalidReviewOutputError("malformed or truncated JSON") from exc

        if not isinstance(decoded, dict):
            raise InvalidReviewOutputError("review JSON must be an object")

        try:
            data = LLMReviewResponse.model_validate(decoded)
        except ValidationError as exc:
            raise InvalidReviewOutputError("schema validation failed") from exc

        return FileReview(
            path=file.path,
            assessment=data.assessment,
            summary=data.summary,
            issues=[
                ReviewIssue(
                    line=issue.line,
                    type=issue.issue_type,
                    severity=issue.severity,
                    message=issue.message,
                    suggestion=issue.suggestion,
                )
                for issue in data.issues[:3]
            ],
            patch=file.patch,
        )

    async def _build_summary(
        self,
        *,
        decision: Decision,
        analyses: list[FileReview],
        completed_analyses: list[FileReview],
        failed_analyses: list[FileReview],
        skipped_analyses: list[FileReview],
        pull_request: PullRequestContext,
        overflow_issues: list[tuple[str, ReviewIssue]],
        comments: list[ReviewComment],
        manifest: ReviewManifest | None = None,
    ) -> str:
        if not completed_analyses:
            return self._compose_structured_summary(
                decision=decision,
                executive_summary=self._fallback_executive_summary(
                    decision=decision,
                    completed_analyses=completed_analyses,
                    failed_analyses=failed_analyses,
                    skipped_analyses=skipped_analyses,
                    overflow_issues=overflow_issues,
                    comments=comments,
                    manifest=manifest,
                ),
                analyses=analyses,
                overflow_issues=overflow_issues,
                comments=comments,
                manifest=manifest,
            )

        issue_count = sum(len(analysis.issues) for analysis in completed_analyses)
        facts = "\n".join(
            [
                f"- {analysis.path}: {analysis.assessment} | {analysis.summary}"
                for analysis in completed_analyses
            ]
        )
        gaps = "\n".join(
            [
                *[f"- {analysis.path}: FAILED ({analysis.error_reason or 'error'})" for analysis in failed_analyses],
                *[f"- {analysis.path}: SKIPPED ({analysis.skip_reason or 'skipped'})" for analysis in skipped_analyses],
                *[
                    f"- {path}: DEFERRED (not reviewed)"
                    for path in (manifest.deferred_paths() if manifest else [])
                ],
                *[
                    f"- {path}: MISSING_PATCH"
                    for path in (manifest.missing_patch_paths() if manifest else [])
                ],
            ]
        )
        overflow = "\n".join(
            [
                f"- {path}:{issue.line} [{issue.severity}/{issue.issue_type}] {issue.message}"
                for path, issue in overflow_issues
            ]
        )

        test_plan_instruction = "- a short test plan section" if self.settings.enable_test_plan else ""
        prompt = f"""
Summarize this pull request review as compact markdown bullets.

PR title: {pull_request.title}
PR URL: {pull_request.html_url}
Coverage: {decision.coverage}
Recommendation: {decision.recommendation}
Files completed: {len(completed_analyses)}
Files failed: {len(failed_analyses)}
Files skipped: {len(skipped_analyses)}
Inline comments posted: {len(comments)}
Total issues found: {issue_count}
Decision rationale: {"; ".join(decision.reasons)}

Per-file review results:
{facts}

Incomplete or skipped files:
{gaps or "- none"}

Issues not posted inline:
{overflow or "- none"}

Write:
- 2 to 4 bullets total
- mention any incomplete coverage or highest-risk findings first
- do not contradict the computed recommendation ({decision.recommendation})
{test_plan_instruction}
""".strip()

        try:
            executive_summary = await self.llm_client.chat(
                messages=[
                    {"role": "system", "content": SUMMARY_SYSTEM_PROMPT},
                    {"role": "user", "content": prompt},
                ],
                model=self.settings.resolved_summary_model,
                fallback_model=self.settings.resolved_fallback_summary_model,
                max_tokens=700,
                temperature=0.0,
            )
            executive_summary = (executive_summary or "").strip()
            if not executive_summary or "ready to merge" in executive_summary.lower():
                executive_summary = self._fallback_executive_summary(
                    decision=decision,
                    completed_analyses=completed_analyses,
                    failed_analyses=failed_analyses,
                    skipped_analyses=skipped_analyses,
                    overflow_issues=overflow_issues,
                    comments=comments,
                    manifest=manifest,
                )
        except Exception:
            self.logger.exception("Falling back to local summary generation")
            executive_summary = self._fallback_executive_summary(
                decision=decision,
                completed_analyses=completed_analyses,
                failed_analyses=failed_analyses,
                skipped_analyses=skipped_analyses,
                overflow_issues=overflow_issues,
                comments=comments,
                manifest=manifest,
            )

        return self._compose_structured_summary(
            decision=decision,
            executive_summary=executive_summary,
            analyses=analyses,
            overflow_issues=overflow_issues,
            comments=comments,
            manifest=manifest,
        )

    def _fallback_executive_summary(
        self,
        *,
        decision: Decision,
        completed_analyses: list[FileReview],
        failed_analyses: list[FileReview],
        skipped_analyses: list[FileReview],
        overflow_issues: list[tuple[str, ReviewIssue]],
        comments: list[ReviewComment],
        manifest: ReviewManifest | None = None,
    ) -> str:
        high_risk = [
            issue
            for analysis in completed_analyses
            for issue in analysis.issues
            if issue.severity in {"high", "critical"}
        ]
        lines = [
            (
                f"- Review recommendation: **{decision.recommendation}** "
                f"(coverage: **{decision.coverage}**, {len(high_risk)} high/critical issue(s) "
                f"across {len(completed_analyses)} completed file(s))."
            ),
        ]
        if failed_analyses:
            failed_paths = ", ".join(f"`{a.path}`" for a in failed_analyses[:5])
            lines.append(f"- Incomplete analysis on {len(failed_analyses)} file(s): {failed_paths}.")
        if manifest and manifest.deferred_paths():
            deferred = ", ".join(f"`{p}`" for p in manifest.deferred_paths()[:5])
            lines.append(f"- Deferred {len(manifest.deferred_paths())} file(s) due to limits: {deferred}.")
        if manifest and manifest.missing_patch_paths():
            missing = ", ".join(f"`{p}`" for p in manifest.missing_patch_paths()[:5])
            lines.append(f"- Missing diff patch for {len(manifest.missing_patch_paths())} file(s): {missing}.")
        if skipped_analyses:
            skipped_paths = ", ".join(f"`{a.path}`" for a in skipped_analyses[:5])
            lines.append(f"- Skipped {len(skipped_analyses)} file(s) requiring coverage check: {skipped_paths}.")
        lines.append(
            f"- Inline comments planned: {len(comments)}. Additional non-inline issues: {len(overflow_issues)}."
        )
        lines.extend(f"- `{analysis.path}`: {analysis.summary}" for analysis in completed_analyses[:3])
        return "\n".join(lines)

    def _compose_structured_summary(
        self,
        *,
        decision: Decision,
        executive_summary: str,
        analyses: list[FileReview],
        overflow_issues: list[tuple[str, ReviewIssue]],
        comments: list[ReviewComment],
        manifest: ReviewManifest | None = None,
        carried_findings: list[Any] | None = None,
        resolved_findings: list[Any] | None = None,
    ) -> str:
        carried = carried_findings or []
        resolved = resolved_findings or []
        completed = [a for a in analyses if not a.skipped and not a.errored]
        failed = [a for a in analyses if a.errored]
        skipped = [a for a in analyses if a.skipped]
        deferred_paths = manifest.deferred_paths() if manifest else []
        missing_patch_paths = manifest.missing_patch_paths() if manifest else []
        issue_count = sum(len(analysis.issues) for analysis in completed)
        recommendation_text = self._recommendation_summary(decision.recommendation)
        badge = self._recommendation_badge(decision.recommendation)
        event_label = decision.github_event or "NO_WRITE"
        overview_rows = [
            ("Recommendation", f"{badge} {decision.recommendation}"),
            ("Coverage", decision.coverage),
            ("Publication event", event_label),
            ("Files completed", str(len(completed))),
            ("Files failed", str(len(failed))),
            ("Files skipped", str(len(skipped))),
            ("Files deferred", str(len(deferred_paths))),
            ("Missing patches", str(len(missing_patch_paths))),
            ("Issues found", str(issue_count)),
            ("Carried findings", str(len(carried))),
            ("Resolved findings", str(len(resolved))),
            ("Inline comments", str(len(comments))),
            ("Additional issues", str(len(overflow_issues))),
        ]
        if manifest is not None:
            counts = manifest.hunk_counts()
            done_hunks = counts["reviewed"] + counts["reused"]
            overview_rows.append(("Hunk coverage", f"{done_hunks}/{counts['eligible']}"))

        lines = [
            "## PR Review",
            "",
            "### Decision",
            "",
            "| Item | Value |",
            "| --- | --- |",
        ]
        lines.extend(f"| {label} | {value} |" for label, value in overview_rows)
        if decision.reasons:
            lines.extend(["", "Reasons: " + "; ".join(decision.reasons)])
        lines.extend(
            [
                "",
                "### Executive Summary",
                "",
                executive_summary.strip() or "- Review completed.",
            ]
        )

        if analyses or deferred_paths or missing_patch_paths:
            lines.extend(
                [
                    "",
                    "### File Summary",
                    "",
                    "| File | Status | Issues | Summary |",
                    "| --- | --- | ---: | --- |",
                ]
            )
            for analysis in analyses[:20]:
                status = "FAILED" if analysis.errored else ("SKIPPED" if analysis.skipped else analysis.assessment)
                lines.append(
                    f"| `{analysis.path}` | {status} | {len(analysis.issues)} | {self._sanitize_table_text(analysis.summary)} |"
                )
            if manifest is not None:
                for mf in manifest.files:
                    if mf.status in {"deferred", "missing_patch"}:
                        lines.append(
                            f"| `{mf.path}` | {mf.status.upper()} | 0 | {self._sanitize_table_text(mf.reason or mf.status)} |"
                        )

        if carried:
            lines.extend(["", "### Carried Findings", ""])
            for finding in carried:
                lines.append(
                    f"- `{finding.primary_path}:{finding.display_line}` [{finding.status}/{finding.severity}] {finding.root_cause}"
                )

        if resolved:
            lines.extend(["", "### Resolved Findings", ""])
            for finding in resolved:
                lines.append(
                    f"- `{finding.primary_path}:{finding.display_line}` [resolved] {finding.root_cause} ({finding.resolution_evidence})"
                )

        risk_lines = self._build_risk_lines(completed, overflow_issues)
        if risk_lines:
            lines.extend(["", "### Key Risks", ""])
            lines.extend(risk_lines)

        if self.settings.enable_test_plan:
            lines.extend(["", "### Suggested Test Plan", ""])
            lines.extend(self._build_test_plan(completed))

        lines.extend(
            [
                "",
                "### Merge Recommendation",
                "",
                f"**{recommendation_text}**",
            ]
        )
        return "\n".join(lines)

    def _build_test_plan(self, analyses: list[FileReview]) -> list[str]:
        focus_areas: list[str] = []
        for analysis in analyses:
            for issue in analysis.issues:
                if issue.issue_type == "security":
                    focus_areas.append("- Exercise authorization, validation, and failure-path tests for the touched code.")
                elif issue.issue_type == "performance":
                    focus_areas.append("- Run a before/after benchmark around the changed hot path.")
                elif issue.issue_type == "bug":
                    focus_areas.append("- Add regression coverage for the changed branch conditions and edge cases.")
        if not focus_areas:
            focus_areas.append("- Run targeted tests for the touched files and a smoke test of the main user flow.")
        deduped: list[str] = []
        for item in focus_areas:
            if item not in deduped:
                deduped.append(item)
        return deduped[:4]

    def _build_risk_lines(
        self,
        analyses: list[FileReview],
        overflow_issues: list[tuple[str, ReviewIssue]],
    ) -> list[str]:
        ranked: list[tuple[str, ReviewIssue]] = []
        for analysis in analyses:
            for issue in analysis.issues:
                ranked.append((analysis.path, issue))
        ranked.extend(overflow_issues)
        ranked.sort(key=lambda item: (self._severity_rank(item[1].severity), item[0], item[1].line))

        lines: list[str] = []
        seen: set[tuple[str, int, str]] = set()
        for path, issue in ranked:
            key = (path, issue.line, issue.message)
            if key in seen:
                continue
            seen.add(key)
            lines.append(
                f"- `{path}:{issue.line}` [{issue.severity}/{issue.issue_type}] {issue.message}"
            )
            if len(lines) == 6:
                break
        return lines

    @staticmethod
    def _severity_rank(severity: str) -> int:
        return {"critical": 0, "high": 1, "medium": 2, "low": 3}.get(severity, 4)

    @staticmethod
    def _sanitize_table_text(text: str) -> str:
        return " ".join(text.replace("|", "/").split())

    @staticmethod
    def _recommendation_badge(recommendation: str) -> str:
        return {
            "no_findings": "🟢",
            "attention": "🟡",
            "incomplete": "⚠️",
            "blocked": "🔴",
            "skipped": "⚪",
        }.get(recommendation, "⚪")

    @staticmethod
    def _recommendation_summary(recommendation: str) -> str:
        return {
            "no_findings": "No issues found in reviewed files; human review is still required",
            "attention": "Review found items requiring attention before merging",
            "incomplete": "Incomplete review — human review is required before merging",
            "blocked": "Do not merge until blocking issues are fixed",
            "skipped": "Review skipped by explicit trusted policy",
        }.get(recommendation, "Human review is required before merging")

    def _build_inline_comments(
        self,
        analyses: list[FileReview],
    ) -> tuple[list[ReviewComment], list[tuple[str, ReviewIssue]]]:
        comments: list[ReviewComment] = []
        overflow_issues: list[tuple[str, ReviewIssue]] = []
        seen: set[tuple[str, int, str]] = set()

        # Prioritize highest-severity issues with deterministic path/line tie-breaks (fixes R09).
        candidates: list[tuple[str, ReviewIssue, set[int]]] = []
        for analysis in analyses:
            valid_lines = extract_added_lines(analysis.patch)
            for issue in analysis.issues:
                issue_key = (analysis.path, issue.line, issue.message)
                if issue_key in seen:
                    continue
                seen.add(issue_key)
                candidates.append((analysis.path, issue, valid_lines))

        candidates.sort(key=lambda item: (self._severity_rank(item[1].severity), item[0], item[1].line))

        for path, issue, valid_lines in candidates:
            if valid_lines and issue.line in valid_lines and len(comments) < self.settings.max_comments_per_review:
                comments.append(
                    ReviewComment(
                        path=path,
                        line=issue.line,
                        body=self._format_comment(issue),
                    )
                )
            else:
                overflow_issues.append((path, issue))

        return comments, overflow_issues

    def _format_comment(self, issue: ReviewIssue) -> str:
        severity_emoji = {
            "critical": "🔴",
            "high": "🔴",
            "medium": "🟡",
            "low": "🟢",
        }.get(issue.severity, "⚪")
        type_label = issue.issue_type.upper()
        body = f"{severity_emoji} **{type_label}** ({issue.severity})\n\n{issue.message}"
        if issue.suggestion:
            body += f"\n\nSuggested fix: {issue.suggestion}"
        return body

    def _determine_event(self, analyses: list[FileReview]) -> str:
        completed = [analysis for analysis in analyses if not analysis.skipped and not analysis.errored]
        failed = [analysis for analysis in analyses if analysis.errored]
        skipped = [analysis for analysis in analyses if analysis.skipped]
        all_issues = [issue for analysis in completed for issue in analysis.issues]
        decision = decide(
            ReviewFacts(
                eligible_count=len(analyses),
                completed_count=len(completed),
                failed_count=len(failed),
                skipped_required_count=len(skipped),
                has_open_finding=bool(all_issues),
                open_high_or_critical_unverified=any(
                    issue.severity in {"high", "critical"} for issue in all_issues
                ),
                publication_mode=self.settings.publication_mode,
                post_review_summary=self.settings.post_review_summary,
            )
        )
        return decision.github_event or "COMMENT"

    def _should_skip_simple_change(self, file: ChangedFile) -> bool:
        if self.settings.review_simple_changes:
            return False
        if file.status in {"added", "removed", "renamed"}:
            return False
        added_lines = [
            line[1:].strip()
            for line in file.patch.splitlines()
            if line.startswith("+") and not line.startswith("+++ ")
        ]
        removed_lines = [
            line[1:].strip()
            for line in file.patch.splitlines()
            if line.startswith("-") and not line.startswith("--- ")
        ]
        meaningful_lines = [line for line in added_lines + removed_lines if line]
        if not meaningful_lines:
            return True
        return all(
            line.startswith(("#", "//", "/*", "*", "<!--"))
            for line in meaningful_lines
        )

    @staticmethod
    def _extract_json_block(text: str) -> str | None:
        stripped = (text or "").strip()
        if not stripped:
            return None
        if stripped.startswith("```"):
            lines = stripped.splitlines()
            if len(lines) < 3 or lines[-1].strip() != "```":
                return None
            stripped = "\n".join(lines[1:-1]).strip()
        if not (stripped.startswith("{") and stripped.endswith("}")):
            return None
        return stripped

    async def answer_review_comment(
        self,
        comment: ReviewCommentContext,
        pull_request: PullRequestContext,
        file: ChangedFile,
    ) -> str:
        prompt = f"""
You are replying to a GitHub pull request review comment.

PR title: {pull_request.title}
PR URL: {pull_request.html_url}
Comment author: {comment.user_login}
File: {comment.path}
Line: {comment.line or "unknown"}

Original comment:
{comment.body}

Diff hunk:
```diff
{comment.diff_hunk or "Unavailable"}
```

Current file content:
```text
{file.content[: self.settings.max_file_context_chars] or "Unavailable"}
```

Reply concisely. Answer directly, explain tradeoffs when relevant, and suggest a concrete next step if the commenter is asking for a fix or clarification.
""".strip()

        return await self.llm_client.chat(
            messages=[
                {"role": "system", "content": "You are a pull request review assistant. Reply in concise markdown."},
                {"role": "user", "content": prompt},
            ],
            model=self.settings.review_model,
            fallback_model=self.settings.resolved_fallback_review_model,
            max_tokens=700,
            temperature=0.1,
        )

    async def answer_pull_request_comment(
        self,
        prompt_text: str,
        pull_request: PullRequestContext,
        review: ReviewOutput | None = None,
    ) -> str:
        findings_context = self._build_findings_context(review)
        prompt = f"""
You are replying to a GitHub pull request conversation comment.

PR title: {pull_request.title}
PR URL: {pull_request.html_url}
PR description:
{pull_request.body or "Unavailable"}

Current review findings:
{findings_context}

User request:
{prompt_text or "Explain the current review concerns and next steps."}

Reply concisely. Base the answer on the current PR review findings, explain tradeoffs when useful, and end with a concrete next step when the user is asking for help.
""".strip()

        return await self.llm_client.chat(
            messages=[
                {"role": "system", "content": "You are a pull request review assistant. Reply in concise markdown."},
                {"role": "user", "content": prompt},
            ],
            model=self.settings.review_model,
            fallback_model=self.settings.resolved_fallback_review_model,
            max_tokens=700,
            temperature=0.1,
        )

    def _build_findings_context(self, review: ReviewOutput | None) -> str:
        if review is None:
            return "No fresh review findings are available."

        lines = [
            f"Recommendation: {review.recommendation} (coverage: {review.coverage}, event: {review.event or 'NO_WRITE'})"
        ]
        for analysis in review.analyses[:8]:
            if analysis.errored:
                lines.append(f"- {analysis.path}: FAILED ({analysis.error_reason or 'error'})")
                continue
            if analysis.skipped:
                lines.append(f"- {analysis.path}: SKIPPED ({analysis.skip_reason or 'skipped'})")
                continue
            issue_summaries = [
                f"{issue.severity}/{issue.issue_type} at line {issue.line}: {issue.message}"
                for issue in analysis.issues[:3]
            ]
            joined_issues = "; ".join(issue_summaries) if issue_summaries else "no material issues reported"
            lines.append(f"- {analysis.path}: {analysis.summary} | {joined_issues}")
        return "\n".join(lines)


def extract_added_lines(patch: str) -> set[int]:
    return _diff_extract_added_lines(patch)
