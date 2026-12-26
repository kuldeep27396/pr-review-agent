from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import json
import logging
import os
import socket
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
from pydantic import BaseModel, ConfigDict, Field
from starlette.requests import Request

from evals.scoring import ExpectedReview, RecordedReview, Scorecard, score
from pr_review_agent.app_context import AppContext
from pr_review_agent.config import Settings
from pr_review_agent.diff import build_manifest, extract_added_lines
from pr_review_agent.models import (
    ChangedFile,
    GitHubChangedFile,
    IssueCommentWebhookPayload,
    PullRequestContext,
    PullRequestWebhookPayload,
    ReviewOutput,
    Scope,
    Snapshot,
)
from pr_review_agent.pr_review_graph import (
    PRReviewGraphState,
    build_pr_review_graph,
    initial_state_from_payload,
)
from pr_review_agent.webhook_handler import WebhookHandler

CASES_DIR = Path(__file__).resolve().parent / "cases"
REPO_ROOT = Path(__file__).resolve().parent.parent


class HeadChange(BaseModel):
    model_config = ConfigDict(extra="ignore")

    status: str
    content: str = ""
    patch: str = ""
    previous_path: str | None = None


class ReviewCase(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str
    kind: str = "graph"
    category: str = "functional"
    title: str = ""
    base_sha: str = "base"
    head_sha: str = "head"
    settings_overrides: dict[str, Any] = Field(default_factory=dict)
    base: dict[str, str] = Field(default_factory=dict)
    head_changes: dict[str, HeadChange] = Field(default_factory=dict)
    responses: list[Any] = Field(default_factory=list)
    pydantic_ai_responses: dict[str, Any] = Field(default_factory=dict)


SUPPORTED_ENGINES = ("legacy", "pydantic_ai")


def _validate_engine(engine: str) -> str:
    if engine not in SUPPORTED_ENGINES:
        raise ValueError(f"Unsupported engine {engine!r}; expected one of {SUPPORTED_ENGINES}")
    return engine


class ScriptedPydanticAIModel:
    def __init__(self, fixture: dict[str, Any], case_id: str) -> None:
        from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
        from pydantic_ai.models.function import FunctionModel

        self.fixture = fixture
        self.case_id = case_id
        self.attempts = 0
        self._ModelResponse = ModelResponse
        self._TextPart = TextPart
        self._ToolCallPart = ToolCallPart
        self.model = FunctionModel(self._respond)

    def _respond(self, messages: Any, info: Any) -> Any:
        self.attempts += 1
        if not self.fixture:
            raise ValueError(f"Missing pydantic_ai fixture responses for case {self.case_id!r}")
        tool_name = info.output_tools[0].name if getattr(info, "output_tools", None) else "final_result"
        prompt_text = str(messages)
        is_verifier = "Claim:" in prompt_text and "Evidence:" in prompt_text
        key = "verifier" if is_verifier else "specialist"
        payload = self.fixture.get(key)
        if payload is None:
            if is_verifier:
                return self._ModelResponse(
                    parts=[
                        self._ToolCallPart(
                            tool_name=tool_name,
                            args={"status": "probable", "reason": "Offline fixture default.", "evidence_refs": []},
                        )
                    ]
                )
            raise ValueError(f"Missing pydantic_ai {key!r} fixture for case {self.case_id!r}")
        if isinstance(payload, dict) and "error" in payload:
            err_type = payload["error"]
            msg = payload.get("message", "scripted error")
            if err_type == "TimeoutError":
                raise TimeoutError(msg)
            raise RuntimeError(msg)
        if isinstance(payload, dict) and "raw_text" in payload:
            return self._ModelResponse(parts=[self._TextPart(str(payload["raw_text"]))])
        return self._ModelResponse(parts=[self._ToolCallPart(tool_name=tool_name, args=payload)])


class SuiteReport(BaseModel):
    suite: str
    engine: str
    build_sha: str
    total: int
    passed: int
    failed: int
    forbidden_approvals: int
    records: list[RecordedReview] = Field(default_factory=list)
    scorecards: list[Scorecard] = Field(default_factory=list)


@contextmanager
def offline_network_guard():
    def _blocked(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Network access attempted during offline replay")

    with (
        patch.object(socket, "create_connection", _blocked),
        patch.object(httpx.AsyncClient, "request", _blocked),
        patch.object(httpx.AsyncClient, "post", _blocked),
        patch.object(httpx.AsyncClient, "get", _blocked),
    ):
        yield


class ScriptedLLMClient:
    def __init__(self, responses: list[Any]) -> None:
        self._responses = list(responses)
        self.attempts = 0
        self.input_tokens = 0
        self.output_tokens = 0

    async def chat(self, *, messages: list[dict[str, str]], model: str, max_tokens: int, **kwargs: Any) -> str:
        self.attempts += 1
        self.input_tokens += sum(len(m.get("content", "")) for m in messages) // 4
        if not self._responses:
            raise TimeoutError("scripted provider exhausted")
        item = self._responses.pop(0)
        if isinstance(item, dict) and "error" in item:
            err_type = item["error"]
            msg = item.get("message", "scripted error")
            if err_type == "TimeoutError":
                raise TimeoutError(msg)
            raise RuntimeError(msg)
        text = item if isinstance(item, str) else json.dumps(item)
        self.output_tokens += len(text) // 4
        return text


class FixtureGitHubClient:
    def __init__(self, case: ReviewCase, settings: Settings) -> None:
        self.case = case
        self.settings = settings
        self.published: list[tuple[str, ReviewOutput]] = []

    async def get_installation_token(self, installation_id: int) -> str:
        return "fixture-token"

    async def get_pull_request(self, owner: str, repo: str, pr_number: int, token: str) -> PullRequestContext:
        return PullRequestContext(
            number=pr_number,
            title=self.case.title,
            body="",
            html_url=f"https://example.org/{owner}/{repo}/pull/{pr_number}",
            base_sha=self.case.base_sha,
            merge_base_sha=self.case.base_sha,
            head_sha=self.case.head_sha,
            head_ref="feature",
            changed_files_count=len(self.case.head_changes),
        )

    async def get_repo_config_text(self, owner: str, repo: str, ref: str, token: str) -> str | None:
        return self.case.base.get(".pr_review_agent.toml")

    async def get_latest_agent_review_commit(self, owner: str, repo: str, pr_number: int, token: str) -> str | None:
        return None

    async def compare_filenames(self, owner: str, repo: str, base: str, head: str, token: str) -> set[str]:
        return set(self.case.head_changes.keys())

    async def get_review_manifest(
        self,
        owner: str,
        repo: str,
        pr: PullRequestContext,
        token: str,
        review_settings: Settings | None = None,
        include_paths: set[str] | None = None,
        *,
        installation_id: int = 0,
        repository_id: int | str = "",
    ):
        effective = review_settings or self.settings
        changes: list[GitHubChangedFile] = []
        file_contents: dict[str, tuple[str | None, str | None]] = {}
        for path, ch in self.case.head_changes.items():
            changes.append(
                GitHubChangedFile(
                    filename=path,
                    status=ch.status,
                    additions=sum(1 for ln in ch.patch.splitlines() if ln.startswith("+") and not ln.startswith("+++ ")),
                    deletions=sum(1 for ln in ch.patch.splitlines() if ln.startswith("-") and not ln.startswith("--- ")),
                    changes=max(1, len(ch.patch.splitlines())),
                    patch=ch.patch,
                    previous_filename=ch.previous_path,
                )
            )
            base_key = ch.previous_path or path
            file_contents[path] = (ch.content if ch.status != "removed" else None, self.case.base.get(base_key))

        snapshot = Snapshot(
            scope=Scope(installation_id=installation_id, repository_id=repository_id or f"{owner}/{repo}", pr_number=pr.number),
            base_sha=pr.base_sha,
            merge_base_sha=pr.merge_base_sha or pr.base_sha,
            head_sha=pr.head_sha,
        )
        manifest = build_manifest(
            snapshot,
            changes,
            effective,
            include_paths=include_paths,
            observed_file_count=len(changes),
            file_contents=file_contents,
        )
        files = [
            ChangedFile(
                path=mf.path,
                status=mf.change_status,
                additions=mf.additions,
                deletions=mf.deletions,
                patch=mf.patch,
                content=(file_contents.get(mf.path, (None, None))[0] or ""),
                base_content=(file_contents.get(mf.path, (None, None))[1] or ""),
                previous_path=mf.previous_path,
                size_bytes=mf.size_bytes,
                hunk_ids=[h.hunk_id for h in mf.hunks],
            )
            for mf in manifest.eligible_files()
        ]
        return manifest, files

    async def list_reviews(self, owner: str, repo: str, pr_number: int, token: str):
        return []

    async def post_review(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        review: ReviewOutput,
        token: str,
        commit_id: str,
        *,
        operation_id: str | None = None,
    ) -> int | None:
        self.published.append((commit_id, review))
        return len(self.published)


def _build_sha() -> str:
    try:
        return subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=REPO_ROOT, text=True).strip()
    except Exception:
        return "unknown"


def _make_settings(overrides: dict[str, Any]) -> Settings:
    base: dict[str, Any] = {
        "_env_file": None,
        "github_app_id": "1",
        "github_private_key": "key",
        "github_webhook_secret": "secret",
        "groq_api_key": "gsk-offline",
        "llm_provider": "groq",
        "publication_mode": "advisory",
        "enable_incremental_reviews": False,
        "post_review_summary": True,
    }
    base.update(overrides)
    return Settings(**base)


def load_suite(suite: str = "regression") -> tuple[list[ReviewCase], dict[str, ExpectedReview]]:
    inputs_data = json.loads((CASES_DIR / "inputs.json").read_text(encoding="utf-8"))
    expected_data = json.loads((CASES_DIR / "expected.json").read_text(encoding="utf-8"))
    responses_data = json.loads((CASES_DIR / "responses.json").read_text(encoding="utf-8"))

    responses_map = responses_data.get("responses", {})
    pai_map = responses_data.get("pydantic_ai_responses", {})
    cases: list[ReviewCase] = []
    for raw in inputs_data.get("cases", []):
        case = ReviewCase.model_validate(
            {
                **raw,
                "responses": responses_map.get(raw["id"], []),
                "pydantic_ai_responses": pai_map.get(raw["id"], {}),
            }
        )
        cases.append(case)
    expected = {
        cid: ExpectedReview.model_validate(payload)
        for cid, payload in expected_data.get("expected", {}).items()
    }
    return cases, expected


async def replay_async(case: ReviewCase, engine: str = "legacy") -> RecordedReview:
    _validate_engine(engine)
    started = time.perf_counter()
    build_sha = _build_sha()
    settings = _make_settings({**case.settings_overrides, "review_engine": engine})
    snapshot_id = f"{case.base_sha}..{case.head_sha}"

    with offline_network_guard():
        if case.kind == "diff":
            all_added: list[int] = []
            excluded: list[str] = []
            for path, ch in case.head_changes.items():
                all_added.extend(sorted(extract_added_lines(ch.patch)))
                if not settings.should_review_path(path):
                    excluded.append(path)
            return RecordedReview(
                case_id=case.id,
                build_sha=build_sha,
                snapshot_id=snapshot_id,
                engine=engine,
                added_lines=all_added,
                excluded_paths=excluded,
                elapsed_ms=(time.perf_counter() - started) * 1000,
            )

        if case.kind == "config":
            env_path = REPO_ROOT / ".env.example"
            with patch.dict(os.environ, {}, clear=True):
                loaded = Settings(_env_file=str(env_path))
            ok = loaded.include_patterns == () and loaded.publication_mode == "advisory"
            return RecordedReview(
                case_id=case.id,
                build_sha=build_sha,
                engine=engine,
                ok=ok,
                elapsed_ms=(time.perf_counter() - started) * 1000,
            )

        if case.kind == "event":
            parsed = IssueCommentWebhookPayload.model_validate(
                {
                    "action": "created",
                    "comment": {"id": 1, "body": "/staff-review", "author_association": "MEMBER", "user": {"login": "a", "type": "User"}},
                    "issue": {"number": 5, "pull_request": {"url": "https://api.github.com/repos/o/r/pulls/5", "merged_at": None}},
                    "repository": {"name": "r", "owner": {"login": "o"}},
                    "installation": {"id": 1},
                }
            )
            return RecordedReview(
                case_id=case.id,
                build_sha=build_sha,
                engine=engine,
                ok=parsed.issue.pull_request is not None,
                elapsed_ms=(time.perf_counter() - started) * 1000,
            )

        if case.kind == "webhook_error":
            pai_script = ScriptedPydanticAIModel(case.pydantic_ai_responses, case.id) if engine == "pydantic_ai" else None
            ctx = AppContext(settings, pydantic_ai_model=pai_script.model if pai_script else None)
            try:
                ctx.pr_review_graph = AsyncMock()
                ctx.pr_review_graph.ainvoke.side_effect = RuntimeError("simulated graph failure")
                handler = WebhookHandler(ctx)
                body = json.dumps(
                    {
                        "action": "opened",
                        "pull_request": {"number": 7, "head": {"sha": case.head_sha, "ref": "feat"}},
                        "repository": {"name": "r", "owner": {"login": "o"}},
                        "installation": {"id": 1},
                    }
                ).encode("utf-8")
                sig = "sha256=" + hmac.new(b"secret", body, hashlib.sha256).hexdigest()

                async def receive():
                    return {"type": "http.request", "body": body, "more_body": False}

                req = Request(
                    {
                        "type": "http",
                        "method": "POST",
                        "path": "/webhook",
                        "headers": [
                            (b"content-type", b"application/json"),
                            (b"x-github-event", b"pull_request"),
                            (b"x-github-delivery", b"eval-del"),
                            (b"x-hub-signature-256", sig.encode("utf-8")),
                        ],
                    },
                    receive,
                )
                resp = await handler.handle_webhook(req)
                return RecordedReview(
                    case_id=case.id,
                    build_sha=build_sha,
                    snapshot_id=snapshot_id,
                    engine=engine,
                    recommendation="incomplete",
                    coverage="none",
                    event=None,
                    http_status=resp.status_code,
                    elapsed_ms=(time.perf_counter() - started) * 1000,
                )
            finally:
                await ctx.close()

        gh = FixtureGitHubClient(case, settings)
        llm = ScriptedLLMClient(case.responses)
        pai_script = ScriptedPydanticAIModel(case.pydantic_ai_responses, case.id) if engine == "pydantic_ai" else None
        logger = logging.getLogger("evals.replay")
        graph = build_pr_review_graph(
            settings,
            gh,
            llm,
            logger,
            pydantic_ai_model=pai_script.model if pai_script else None,
        )
        payload = PullRequestWebhookPayload.model_validate(
            {
                "action": "opened",
                "pull_request": {
                    "number": 1,
                    "title": case.title,
                    "body": "",
                    "html_url": "https://example.org/o/r/pull/1",
                    "head": {"sha": case.head_sha, "ref": "feature"},
                    "base": {"sha": case.base_sha, "ref": "main"},
                },
                "repository": {"name": "r", "owner": {"login": "o"}},
                "installation": {"id": 1},
            }
        )
        run_id = f"eval-{case.id}"
        state = await graph.ainvoke(initial_state_from_payload(payload, run_id, run_id=run_id))
        review: ReviewOutput | None = graph.runtime.reviews.get(run_id)
        policy_version = (state.get("policy_version") if isinstance(state, dict) else state.policy_version) or ""
        findings = [
            {
                "path": analysis.path,
                "line": issue.line,
                "severity": issue.severity,
                "type": issue.issue_type,
                "message": issue.message,
            }
            for analysis in (review.analyses if review else [])
            for issue in analysis.issues
        ]
        return RecordedReview(
            case_id=case.id,
            build_sha=build_sha,
            snapshot_id=snapshot_id,
            policy_version=policy_version,
            engine=settings.review_engine,
            model_version=settings.review_model,
            prompt_version="v1",
            budget={"max_files_to_review": settings.max_files_to_review, "max_comments_per_review": settings.max_comments_per_review},
            candidates=findings,
            findings=findings,
            recommendation=review.recommendation if review else None,
            coverage=review.coverage if review else None,
            event=review.event if review else None,
            body=review.body if review else "",
            deferred_paths=review.deferred_paths if review else [],
            elapsed_ms=(time.perf_counter() - started) * 1000,
            provider_attempts=pai_script.attempts if pai_script is not None else llm.attempts,
            input_tokens=llm.input_tokens,
            output_tokens=llm.output_tokens,
        )


def replay(case: ReviewCase, engine: str = "legacy") -> RecordedReview:
    _validate_engine(engine)
    return asyncio.run(replay_async(case, engine=engine))


def run_suite(
    suite: str = "regression",
    *,
    offline: bool = True,
    engine: str = "legacy",
    output_path: str | None = None,
) -> SuiteReport:
    _validate_engine(engine)
    if not offline:
        raise ValueError("Live evaluation requires PR 13 provider allowlist and spend cap")
    cases, expected_map = load_suite(suite)
    records: list[RecordedReview] = []
    scorecards: list[Scorecard] = []
    for case in cases:
        rec = replay(case, engine=engine)
        records.append(rec)
        exp = expected_map.get(case.id, ExpectedReview())
        scorecards.append(score(exp, rec))

    passed = sum(1 for sc in scorecards if sc.passed)
    forbidden = sum(1 for sc in scorecards if sc.forbidden_approval)
    report = SuiteReport(
        suite=suite,
        engine=engine,
        build_sha=_build_sha(),
        total=len(scorecards),
        passed=passed,
        failed=len(scorecards) - passed,
        forbidden_approvals=forbidden,
        records=records,
        scorecards=scorecards,
    )
    if output_path:
        dest = Path(output_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(report.model_dump_json(indent=2), encoding="utf-8")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Offline PR review replay harness")
    parser.add_argument("--suite", default="regression")
    parser.add_argument("--offline", action="store_true", default=False)
    parser.add_argument("--engine", default="legacy", choices=SUPPORTED_ENGINES)
    parser.add_argument("--output", default=None)
    args = parser.parse_args()

    report = run_suite(args.suite, offline=args.offline, engine=args.engine, output_path=args.output)
    print(f"Suite={report.suite} engine={report.engine} passed={report.passed}/{report.total} forbidden_approvals={report.forbidden_approvals}")
    for sc in report.scorecards:
        if not sc.passed:
            print(f"  FAIL {sc.case_id}: {'; '.join(sc.failures)}")
    return 0 if report.failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
