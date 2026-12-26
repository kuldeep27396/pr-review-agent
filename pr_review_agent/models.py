from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from pr_review_agent.policy import CoverageStatus, GitHubReviewEvent, Recommendation

IssueType = Literal["bug", "security", "performance", "maintainability", "best-practice"]
IssueSeverity = Literal["critical", "high", "medium", "low"]


class AppBaseModel(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class Scope(AppBaseModel):
    installation_id: int
    repository_id: int | str
    pr_number: int


class Snapshot(AppBaseModel):
    scope: Scope
    base_sha: str
    merge_base_sha: str
    head_sha: str


class PullRequestContext(AppBaseModel):
    number: int
    title: str
    body: str = ""
    html_url: str
    head_sha: str
    head_ref: str
    base_sha: str = ""
    base_ref: str = ""
    merge_base_sha: str = ""
    changed_files_count: int | None = None
    state: str = "open"


class ChangedFile(AppBaseModel):
    path: str
    status: str
    additions: int
    deletions: int
    patch: str = ""
    content: str = ""
    base_content: str = ""
    previous_path: str | None = None
    size_bytes: int | None = None
    hunk_ids: list[str] = Field(default_factory=list)


class ReviewIssue(AppBaseModel):
    line: int
    issue_type: str = Field(alias="type")
    severity: str
    message: str
    suggestion: str = ""


class LLMReviewIssue(StrictModel):
    line: int = Field(ge=1)
    issue_type: IssueType = Field(alias="type")
    severity: IssueSeverity
    message: str
    suggestion: str = ""

    @field_validator("line", mode="before")
    @classmethod
    def _reject_bool_and_non_int_line(cls, value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("line must be a positive integer")
        return value

    @field_validator("issue_type", "severity", mode="before")
    @classmethod
    def _normalize_label(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip().lower()
        return value

    @field_validator("message", mode="before")
    @classmethod
    def _require_nonblank_message(cls, value: Any) -> str:
        if not isinstance(value, str):
            raise ValueError("message must be a nonblank string")
        stripped = value.strip()
        if not stripped:
            raise ValueError("message must not be blank")
        return stripped

    @field_validator("suggestion", mode="before")
    @classmethod
    def _normalize_suggestion(cls, value: Any) -> str:
        if value is None:
            return ""
        if not isinstance(value, str):
            raise ValueError("suggestion must be a string")
        return value.strip()


class FileReview(AppBaseModel):
    path: str
    assessment: str
    summary: str
    issues: list[ReviewIssue] = Field(default_factory=list)
    skipped: bool = False
    skip_reason: str = ""
    patch: str = ""
    errored: bool = False
    error_reason: str = ""


class ReviewComment(AppBaseModel):
    path: str
    line: int
    body: str


class ReviewOutput(AppBaseModel):
    event: GitHubReviewEvent | None
    body: str
    comments: list[ReviewComment]
    analyses: list[FileReview]
    coverage: CoverageStatus = "none"
    recommendation: Recommendation = "incomplete"
    reasons: list[str] = Field(default_factory=list)
    deferred_paths: list[str] = Field(default_factory=list)
    missing_patch_paths: list[str] = Field(default_factory=list)


class ReviewCommentContext(AppBaseModel):
    comment_id: int
    body: str
    path: str = ""
    diff_hunk: str = ""
    line: int | None = None
    user_login: str = ""
    in_reply_to_id: int | None = None


class LLMReviewResponse(StrictModel):
    assessment: GitHubReviewEvent
    summary: str
    issues: list[LLMReviewIssue]

    @field_validator("assessment", mode="before")
    @classmethod
    def _normalize_assessment(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip().upper()
        return value

    @field_validator("summary", mode="before")
    @classmethod
    def _require_nonblank_summary(cls, value: Any) -> str:
        if not isinstance(value, str):
            raise ValueError("summary must be a nonblank string")
        stripped = value.strip()
        if not stripped:
            raise ValueError("summary must not be blank")
        return stripped

    @model_validator(mode="after")
    def _check_consistency(self) -> "LLMReviewResponse":
        if self.assessment == "REQUEST_CHANGES" and not self.issues:
            raise ValueError("REQUEST_CHANGES requires at least one issue")
        if self.assessment == "APPROVE" and self.issues:
            raise ValueError("APPROVE cannot include reported issues")
        return self


class GitHubAccount(AppBaseModel):
    login: str
    type: str | None = None


class GitHubRepository(AppBaseModel):
    name: str
    owner: GitHubAccount


class GitHubInstallation(AppBaseModel):
    id: int


class GitHubHead(AppBaseModel):
    sha: str
    ref: str


class GitHubPullRequest(AppBaseModel):
    number: int
    title: str = ""
    body: str = ""
    html_url: str = ""
    head: GitHubHead
    base: GitHubHead | None = None
    changed_files: int | None = None
    state: str = "open"

    @field_validator("title", "body", "html_url", mode="before")
    @classmethod
    def _normalize_nullable_text(cls, value: Any) -> str:
        return "" if value is None else str(value)

    @field_validator("state", mode="before")
    @classmethod
    def _normalize_state(cls, value: Any) -> str:
        return "open" if value is None else str(value)

    def to_context(self) -> PullRequestContext:
        return PullRequestContext(
            number=self.number,
            title=self.title,
            body=self.body,
            html_url=self.html_url,
            head_sha=self.head.sha,
            head_ref=self.head.ref,
            base_sha=self.base.sha if self.base else "",
            base_ref=self.base.ref if self.base else "",
            changed_files_count=self.changed_files,
            state=self.state,
        )


class PullRequestWebhookPayload(AppBaseModel):
    action: str
    pull_request: GitHubPullRequest
    repository: GitHubRepository
    installation: GitHubInstallation


class GitHubReviewComment(AppBaseModel):
    id: int
    body: str = ""
    path: str = ""
    diff_hunk: str = ""
    line: int | None = None
    in_reply_to_id: int | None = None
    author_association: str | None = None
    updated_at: str | None = None
    user: GitHubAccount | None = None

    @field_validator("body", "path", "diff_hunk", mode="before")
    @classmethod
    def _normalize_nullable_text(cls, value: Any) -> str:
        return "" if value is None else str(value)


class ReviewCommentWebhookPayload(AppBaseModel):
    action: Literal["created"] | str
    comment: GitHubReviewComment
    pull_request: GitHubPullRequest
    repository: GitHubRepository
    installation: GitHubInstallation


class GitHubIssuePullRequestRef(AppBaseModel):
    url: str | None = None


class GitHubIssue(AppBaseModel):
    number: int
    pull_request: GitHubIssuePullRequestRef | None = None


class GitHubIssueComment(AppBaseModel):
    id: int
    body: str = ""
    author_association: str | None = None
    updated_at: str | None = None
    user: GitHubAccount | None = None

    @field_validator("body", mode="before")
    @classmethod
    def _normalize_nullable_text(cls, value: Any) -> str:
        return "" if value is None else str(value)


class IssueCommentWebhookPayload(AppBaseModel):
    action: Literal["created"] | str
    comment: GitHubIssueComment
    issue: GitHubIssue
    repository: GitHubRepository
    installation: GitHubInstallation


class GitHubChangedFile(AppBaseModel):
    filename: str
    status: str
    additions: int = 0
    deletions: int = 0
    changes: int = 0
    patch: str = ""
    previous_filename: str | None = None
    sha: str | None = None

    @field_validator("patch", mode="before")
    @classmethod
    def _normalize_nullable_patch(cls, value: Any) -> str:
        return "" if value is None else str(value)


class GitHubReviewRecord(AppBaseModel):
    id: int | None = None
    body: str = ""
    commit_id: str | None = None
    user: GitHubAccount | None = None

    @field_validator("body", mode="before")
    @classmethod
    def _normalize_nullable_body(cls, value: Any) -> str:
        return "" if value is None else str(value)


class GitHubCompareFile(AppBaseModel):
    filename: str


class GitHubMergeBaseCommit(AppBaseModel):
    sha: str


class GitHubCompareResponse(AppBaseModel):
    files: list[GitHubCompareFile] = Field(default_factory=list)
    merge_base_commit: GitHubMergeBaseCommit | None = None
