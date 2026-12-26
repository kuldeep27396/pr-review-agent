from __future__ import annotations

import base64
import time
from typing import Any
from urllib.parse import quote

import httpx
import jwt

from pr_review_agent.config import Settings
from pr_review_agent.diff import (
    ReviewManifest,
    build_manifest,
    build_unified_diff,
    is_binary_content,
    is_binary_path,
    matches_glob,
)
from pr_review_agent.models import (
    ChangedFile,
    GitHubChangedFile,
    GitHubCompareResponse,
    GitHubIssueComment,
    GitHubPullRequest,
    GitHubReviewComment,
    GitHubReviewRecord,
    PullRequestContext,
    ReviewOutput,
    Scope,
    Snapshot,
)
from pr_review_agent.policy import enforce_publication_mode


class GitHubClient:
    api_url = "https://api.github.com"
    review_marker = "<!-- pr-review-agent -->"

    def __init__(self, settings: Settings, logger: Any) -> None:
        self.settings = settings
        self.logger = logger
        timeout = max(10.0, settings.review_timeout_ms / 1000)
        self.client = httpx.AsyncClient(base_url=self.api_url, timeout=timeout)

    async def aclose(self) -> None:
        await self.client.aclose()

    def _build_app_jwt(self) -> str:
        now = int(time.time())
        payload = {
            "iat": now - 60,
            "exp": now + 540,
            "iss": self.settings.github_app_id,
        }
        return jwt.encode(
            payload,
            self.settings.normalized_private_key,
            algorithm="RS256",
        )

    def _default_headers(self, token: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    async def _request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        json: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> httpx.Response:
        response = await self.client.request(
            method,
            url,
            headers=headers,
            json=json,
            params=params,
        )
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            request_id = exc.response.headers.get("x-github-request-id", "")
            self.logger.error(
                "GitHub API request failed method=%s path=%s status=%s request_id=%s",
                method,
                url,
                exc.response.status_code,
                request_id,
            )
            raise
        return response

    async def get_installation_token(self, installation_id: int) -> str:
        token = self._build_app_jwt()
        response = await self._request(
            "POST",
            f"/app/installations/{installation_id}/access_tokens",
            headers=self._default_headers(token),
        )
        return response.json()["token"]

    async def _installation_request(
        self,
        method: str,
        url: str,
        installation_token: str,
        *,
        json: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> httpx.Response:
        return await self._request(
            method,
            url,
            headers=self._default_headers(installation_token),
            json=json,
            params=params,
        )

    async def get_pull_request(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        installation_token: str,
    ) -> PullRequestContext:
        response = await self._installation_request(
            "GET",
            f"/repos/{owner}/{repo}/pulls/{pr_number}",
            installation_token,
        )
        return GitHubPullRequest.model_validate(response.json()).to_context()

    async def list_pull_request_files(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        installation_token: str,
    ) -> list[GitHubChangedFile]:
        files: list[GitHubChangedFile] = []
        page = 1
        while True:
            response = await self._installation_request(
                "GET",
                f"/repos/{owner}/{repo}/pulls/{pr_number}/files",
                installation_token,
                params={"per_page": 100, "page": page},
            )
            batch = [GitHubChangedFile.model_validate(item) for item in response.json()]
            if not batch:
                break
            files.extend(batch)
            if len(batch) < 100:
                break
            page += 1
        return files

    async def get_file_content(
        self,
        owner: str,
        repo: str,
        path: str,
        ref: str,
        installation_token: str,
    ) -> str:
        response = await self._installation_request(
            "GET",
            f"/repos/{owner}/{repo}/contents/{quote(path, safe='/')}",
            installation_token,
            params={"ref": ref},
        )
        data = response.json()
        encoded = data.get("content")
        if not encoded:
            return ""
        return base64.b64decode(encoded).decode("utf-8", errors="replace")

    async def get_optional_file_content(
        self,
        owner: str,
        repo: str,
        path: str,
        ref: str,
        installation_token: str,
    ) -> str | None:
        response = await self.client.request(
            "GET",
            f"/repos/{owner}/{repo}/contents/{quote(path, safe='/')}",
            headers=self._default_headers(installation_token),
            params={"ref": ref},
        )
        if response.status_code == 404:
            return None
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            request_id = exc.response.headers.get("x-github-request-id", "")
            self.logger.error(
                "GitHub API request failed method=GET path=%s status=%s request_id=%s",
                f"/repos/{owner}/{repo}/contents/{quote(path, safe='/')}",
                exc.response.status_code,
                request_id,
            )
            raise

        data = response.json()
        encoded = data.get("content")
        if not encoded:
            return ""
        return base64.b64decode(encoded).decode("utf-8", errors="replace")

    async def get_repo_config_text(
        self,
        owner: str,
        repo: str,
        ref: str,
        installation_token: str,
    ) -> str | None:
        return await self.get_optional_file_content(
            owner,
            repo,
            self.settings.config_file_path,
            ref,
            installation_token,
        )

    async def get_merge_base(
        self,
        owner: str,
        repo: str,
        base_sha: str,
        head_sha: str,
        installation_token: str,
    ) -> str:
        if not base_sha or not head_sha:
            return base_sha
        try:
            response = await self._installation_request(
                "GET",
                f"/repos/{owner}/{repo}/compare/{base_sha}...{head_sha}",
                installation_token,
            )
            data = GitHubCompareResponse.model_validate(response.json())
            if data.merge_base_commit and data.merge_base_commit.sha:
                return data.merge_base_commit.sha
        except httpx.HTTPError:
            self.logger.warning(
                "Could not resolve merge base owner=%s repo=%s base=%s head=%s",
                owner,
                repo,
                base_sha,
                head_sha,
            )
        return base_sha

    async def get_review_manifest(
        self,
        owner: str,
        repo: str,
        pr: PullRequestContext,
        installation_token: str,
        review_settings: Settings | None = None,
        include_paths: set[str] | None = None,
        *,
        installation_id: int = 0,
        repository_id: int | str = "",
    ) -> tuple[ReviewManifest, list[ChangedFile]]:
        effective_settings = review_settings or self.settings
        pinned_base = pr.merge_base_sha or pr.base_sha
        snapshot = Snapshot(
            scope=Scope(
                installation_id=installation_id,
                repository_id=repository_id or f"{owner}/{repo}",
                pr_number=pr.number,
            ),
            base_sha=pr.base_sha,
            merge_base_sha=pinned_base,
            head_sha=pr.head_sha,
        )

        raw_files = await self.list_pull_request_files(owner, repo, pr.number, installation_token)
        # Re-read PR metadata after paginated file listing to detect concurrent pushes.
        verified_pr = await self.get_pull_request(owner, repo, pr.number, installation_token)
        snapshot_consistent = verified_pr.head_sha == pr.head_sha and (
            not pr.base_sha or not verified_pr.base_sha or verified_pr.base_sha == pr.base_sha
        )
        observed_count = verified_pr.changed_files_count
        if observed_count is None:
            observed_count = pr.changed_files_count

        if not snapshot_consistent:
            self.logger.warning(
                "Discarding mixed snapshot owner=%s repo=%s pr=%s expected_head=%s actual_head=%s",
                owner,
                repo,
                pr.number,
                pr.head_sha,
                verified_pr.head_sha,
            )
            manifest = build_manifest(
                snapshot,
                raw_files,
                effective_settings,
                include_paths=include_paths,
                observed_file_count=observed_count,
                snapshot_consistent=False,
            )
            return manifest, []

        file_contents: dict[str, tuple[str | None, str | None]] = {}
        generated_paths: set[str] = set()
        eligible_fetched = 0

        for item in raw_files:
            path = item.filename
            if include_paths is not None and path not in include_paths:
                continue
            if is_binary_path(path):
                continue
            if effective_settings.include_patterns and not any(
                matches_glob(path, pattern) for pattern in effective_settings.include_patterns
            ):
                continue
            if any(matches_glob(path, pattern) for pattern in effective_settings.exclude_patterns):
                continue
            if eligible_fetched >= effective_settings.max_files_to_review and item.patch:
                continue

            head_content: str | None = None
            base_content: str | None = None

            if item.status != "removed" and pr.head_sha:
                try:
                    head_content = await self.get_optional_file_content(
                        owner, repo, path, pr.head_sha, installation_token
                    )
                except httpx.HTTPError:
                    head_content = None

            needs_base = (
                item.status == "removed"
                or (not item.patch and item.status != "added")
            )
            base_lookup_path = item.previous_filename or path
            if needs_base and pinned_base:
                try:
                    base_content = await self.get_optional_file_content(
                        owner, repo, base_lookup_path, pinned_base, installation_token
                    )
                except httpx.HTTPError:
                    base_content = None

            if head_content is not None and self._is_generated_file(path, head_content, effective_settings):
                generated_paths.add(path)
            elif (
                item.status == "removed"
                and base_content is not None
                and self._is_generated_file(path, base_content, effective_settings)
            ):
                generated_paths.add(path)
            else:
                if not is_binary_content(head_content) and not is_binary_content(base_content):
                    eligible_fetched += 1

            file_contents[path] = (head_content, base_content)

        manifest = build_manifest(
            snapshot,
            raw_files,
            effective_settings,
            include_paths=include_paths,
            observed_file_count=observed_count,
            api_truncated=len(raw_files) >= 3000,
            snapshot_consistent=True,
            file_contents=file_contents,
            generated_paths=generated_paths,
        )

        result: list[ChangedFile] = []
        for mf in manifest.eligible_files():
            head_content, base_content = file_contents.get(mf.path, (None, None))
            patch = mf.patch
            if not patch and head_content is not None and base_content is not None:
                patch = build_unified_diff(mf.path, base_content, head_content)
            result.append(
                ChangedFile(
                    path=mf.path,
                    status=mf.change_status,
                    additions=mf.additions,
                    deletions=mf.deletions,
                    patch=patch,
                    content=head_content or "",
                    base_content=base_content or "",
                    previous_path=mf.previous_path,
                    size_bytes=mf.size_bytes,
                    hunk_ids=[h.hunk_id for h in mf.hunks],
                )
            )
        return manifest, result

    async def get_reviewable_files(
        self,
        owner: str,
        repo: str,
        pr: PullRequestContext,
        installation_token: str,
        review_settings: Settings | None = None,
        include_paths: set[str] | None = None,
    ) -> list[ChangedFile]:
        _, files = await self.get_review_manifest(
            owner,
            repo,
            pr,
            installation_token,
            review_settings=review_settings,
            include_paths=include_paths,
        )
        return files

    def _is_generated_file(self, path: str, content: str, review_settings: Settings) -> bool:
        if self._has_generated_header_marker(content, review_settings):
            return True
        if path.endswith((".min.js", ".min.css")):
            return True
        lines = content.splitlines()
        if content and len(content) > 5000 and len(lines) <= 10:
            return True
        return False

    @staticmethod
    def _has_generated_header_marker(content: str, review_settings: Settings) -> bool:
        comment_prefixes = ("#", "//", "/*", "*", "<!--", "--", ";")
        candidate_lines = [line.strip().lower() for line in content.splitlines()[:20] if line.strip()]
        for line in candidate_lines:
            if not line.startswith(comment_prefixes):
                continue
            if any(marker.lower() in line for marker in review_settings.generated_markers):
                return True
        return False

    async def list_reviews(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        installation_token: str,
    ) -> list[GitHubReviewRecord]:
        reviews: list[GitHubReviewRecord] = []
        page = 1
        while True:
            response = await self._installation_request(
                "GET",
                f"/repos/{owner}/{repo}/pulls/{pr_number}/reviews",
                installation_token,
                params={"per_page": 100, "page": page},
            )
            batch = [GitHubReviewRecord.model_validate(item) for item in response.json()]
            if not batch:
                break
            reviews.extend(batch)
            if len(batch) < 100:
                break
            page += 1
        return reviews

    async def get_latest_agent_review_commit(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        installation_token: str,
    ) -> str | None:
        reviews = await self.list_reviews(owner, repo, pr_number, installation_token)
        for review in reversed(reviews):
            body = review.body or ""
            if self.review_marker in body:
                return review.commit_id
        return None

    async def compare_filenames(
        self,
        owner: str,
        repo: str,
        base: str,
        head: str,
        installation_token: str,
    ) -> set[str]:
        response = await self._installation_request(
            "GET",
            f"/repos/{owner}/{repo}/compare/{base}...{head}",
            installation_token,
        )
        data = GitHubCompareResponse.model_validate(response.json())
        return {item.filename for item in data.files}

    async def post_review(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        review: ReviewOutput,
        installation_token: str,
        commit_id: str,
        *,
        operation_id: str | None = None,
    ) -> int | None:
        effective_event = enforce_publication_mode(
            review.event,
            self.settings.publication_mode,
            allow_blocking=self.settings.publication_mode in {"blocking", "approval"},
            allow_auto_approve=self.settings.publication_mode == "approval",
        )
        if effective_event is None:
            self.logger.info(
                "Skipping GitHub review write owner=%s repo=%s pr=%s mode=%s",
                owner,
                repo,
                pr_number,
                self.settings.publication_mode,
            )
            return None
        op_marker = f"\n<!-- pr-review-agent:op={operation_id} -->" if operation_id else ""
        payload: dict[str, Any] = {
            "event": effective_event,
            "body": f"{self.review_marker}{op_marker}\n{review.body}",
            "commit_id": commit_id,
        }
        if review.comments:
            payload["comments"] = [
                {
                    "path": comment.path,
                    "line": comment.line,
                    "body": comment.body,
                }
                for comment in review.comments
            ]
        response = await self._installation_request(
            "POST",
            f"/repos/{owner}/{repo}/pulls/{pr_number}/reviews",
            installation_token,
            json=payload,
        )
        try:
            data = response.json()
            if isinstance(data, dict) and data.get("id") is not None:
                return int(data["id"])
        except Exception:
            pass
        return None

    async def list_review_comments(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        installation_token: str,
    ) -> list[GitHubReviewComment]:
        comments: list[GitHubReviewComment] = []
        page = 1
        while True:
            response = await self._installation_request(
                "GET",
                f"/repos/{owner}/{repo}/pulls/{pr_number}/comments",
                installation_token,
                params={"per_page": 100, "page": page},
            )
            batch = [GitHubReviewComment.model_validate(item) for item in response.json()]
            if not batch:
                break
            comments.extend(batch)
            if len(batch) < 100:
                break
            page += 1
        return comments

    async def reply_to_review_comment(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        in_reply_to: int,
        body: str,
        installation_token: str,
    ) -> int | None:
        response = await self._installation_request(
            "POST",
            f"/repos/{owner}/{repo}/pulls/{pr_number}/comments",
            installation_token,
            json={"body": body, "in_reply_to": in_reply_to},
        )
        try:
            data = response.json()
            if isinstance(data, dict) and data.get("id") is not None:
                return int(data["id"])
        except Exception:
            pass
        return None

    async def list_issue_comments(
        self,
        owner: str,
        repo: str,
        issue_number: int,
        installation_token: str,
    ) -> list[GitHubIssueComment]:
        comments: list[GitHubIssueComment] = []
        page = 1
        while True:
            response = await self._installation_request(
                "GET",
                f"/repos/{owner}/{repo}/issues/{issue_number}/comments",
                installation_token,
                params={"per_page": 100, "page": page},
            )
            batch = [GitHubIssueComment.model_validate(item) for item in response.json()]
            if not batch:
                break
            comments.extend(batch)
            if len(batch) < 100:
                break
            page += 1
        return comments

    async def post_issue_comment(
        self,
        owner: str,
        repo: str,
        issue_number: int,
        body: str,
        installation_token: str,
    ) -> int | None:
        response = await self._installation_request(
            "POST",
            f"/repos/{owner}/{repo}/issues/{issue_number}/comments",
            installation_token,
            json={"body": body},
        )
        try:
            data = response.json()
            if isinstance(data, dict) and data.get("id") is not None:
                return int(data["id"])
        except Exception:
            pass
        return None
