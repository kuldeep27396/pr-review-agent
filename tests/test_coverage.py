import json
import logging
import unittest
from unittest.mock import AsyncMock

from pr_review_agent.config import Settings
from pr_review_agent.diff import (
    build_manifest,
    build_unified_diff,
    matches_glob,
    parse_hunks,
    split_file_chunks,
)
from pr_review_agent.github import GitHubClient
from pr_review_agent.models import (
    ChangedFile,
    GitHubChangedFile,
    PullRequestContext,
    Scope,
    Snapshot,
)
from pr_review_agent.review import ReviewService, extract_added_lines


def _settings(**overrides) -> Settings:
    defaults = dict(
        _env_file=None,
        github_app_id="1",
        github_private_key="key",
        github_webhook_secret="secret",
        groq_api_key="gsk-test",
        llm_provider="groq",
        post_review_summary=True,
        max_files_to_review=10,
        max_patch_chars=12000,
    )
    defaults.update(overrides)
    return Settings(**defaults)


def _snapshot(head_sha: str = "head1", base_sha: str = "base1") -> Snapshot:
    return Snapshot(
        scope=Scope(installation_id=1, repository_id=2, pr_number=7),
        base_sha=base_sha,
        merge_base_sha=base_sha,
        head_sha=head_sha,
    )


def _pr(changed_files_count: int | None = None) -> PullRequestContext:
    return PullRequestContext(
        number=7,
        title="Coverage test",
        html_url="https://example.org/7",
        base_sha="base1",
        merge_base_sha="base1",
        head_sha="head1",
        head_ref="feature",
        changed_files_count=changed_files_count,
    )


class CoverageTests(unittest.IsolatedAsyncioTestCase):
    def test_r10_added_lines_with_leading_plus_plus_plus(self):
        patch = "@@ -10,0 +10,2 @@\n+++count;\n+save(count);"
        self.assertEqual(extract_added_lines(patch), {10, 11})

    def test_parse_hunks_tracks_old_and_new_sides_across_multiple_hunks(self):
        patch = (
            "@@ -1,3 +1,3 @@\n"
            " a = 1\n"
            "-b = 2\n"
            "+b = 3\n"
            " c = 4\n"
            "@@ -20,2 +20,3 @@\n"
            "---dec;\n"
            "+++inc;\n"
            "+done = True\n"
        )
        hunks = parse_hunks(patch, path="counter.cpp")
        self.assertEqual(len(hunks), 2)
        self.assertEqual(hunks[0].deleted_lines, [2])
        self.assertEqual(hunks[0].added_lines, [2])
        self.assertEqual(hunks[1].deleted_lines, [20])
        self.assertEqual(hunks[1].added_lines, [20, 21])

    def test_r12_nested_glob_excludes_vendor_subdirectories(self):
        self.assertTrue(matches_glob("vendor/tools/x.py", "vendor/**"))
        self.assertTrue(matches_glob("vendor/x.py", "vendor/**"))
        self.assertFalse(matches_glob("src/vendor/x.py", "vendor/**"))
        settings = _settings(exclude_patterns=("vendor/**",))
        self.assertFalse(settings.should_review_path("vendor/tools/x.py"))
        self.assertTrue(settings.should_review_path("src/app.py"))

    async def test_r03_short_boundary_change_is_reviewed(self):
        model = AsyncMock()
        model.chat.side_effect = [
            json.dumps({"assessment": "APPROVE", "summary": "Checked boundary.", "issues": []}),
            "- Boundary checked.",
        ]
        service = ReviewService(_settings(review_simple_changes=False), model, logging.getLogger("cov"))
        file = ChangedFile(
            path="limit.py",
            status="modified",
            additions=1,
            deletions=1,
            patch="@@ -1 +1 @@\n-return x < 10\n+return x <= 10\n",
            content="def ok(x):\n    return x <= 10\n",
        )
        result = await service.review_pull_request([file], _pr())
        self.assertGreaterEqual(model.chat.await_count, 1)
        self.assertEqual(result.coverage, "complete")
        self.assertEqual(result.recommendation, "no_findings")

    async def test_r04_missing_patch_is_not_silently_approved(self):
        model = AsyncMock()
        service = ReviewService(_settings(), model, logging.getLogger("cov"))
        file = ChangedFile(
            path="big.py",
            status="modified",
            additions=5,
            deletions=2,
            patch="",
            content="",
        )
        result = await service.review_pull_request([file], _pr())
        self.assertEqual(result.event, "COMMENT")
        self.assertEqual(result.recommendation, "incomplete")
        self.assertNotIn("ready to merge", result.body.lower())

    def test_r04_reconstruct_unified_diff_from_pinned_versions(self):
        diff = build_unified_diff("calc.py", "def f():\n    return 1\n", "def f():\n    return 2\n")
        hunks = parse_hunks(diff, path="calc.py")
        self.assertEqual(len(hunks), 1)
        self.assertEqual(hunks[0].added_lines, [2])
        self.assertEqual(hunks[0].deleted_lines, [2])

    def test_r05_manifest_accounts_for_all_11_files_when_limit_is_10(self):
        changes = [
            GitHubChangedFile(
                filename=f"src/f{i}.py",
                status="modified",
                additions=1,
                deletions=1,
                changes=2,
                patch="@@ -1 +1 @@\n-return x < 1\n+return x <= 1\n",
            )
            for i in range(11)
        ]
        manifest = build_manifest(_snapshot(), changes, _settings(max_files_to_review=10))
        self.assertEqual(len(manifest.files), 11)
        self.assertEqual(len(manifest.deferred_paths()), 1)
        self.assertEqual(manifest.deferred_paths(), ["src/f10.py"])
        for mf in manifest.files[:10]:
            manifest.mark_file_hunks(mf.path, "reviewed")
        self.assertEqual(manifest.coverage_status(), "partial")

    async def test_capped_review_discloses_10_of_11_and_missing_file_in_summary(self):
        changes = [
            GitHubChangedFile(
                filename=f"src/f{i}.py",
                status="modified",
                additions=1,
                deletions=1,
                changes=2,
                patch="@@ -1 +1 @@\n-return x < 1\n+return x <= 1\n",
            )
            for i in range(11)
        ]
        settings = _settings(max_files_to_review=10)
        manifest = build_manifest(_snapshot(), changes, settings)
        files = [
            ChangedFile(path=mf.path, status=mf.change_status, additions=1, deletions=1, patch=mf.patch)
            for mf in manifest.eligible_files()
        ]
        clean = json.dumps({"assessment": "APPROVE", "summary": "Safe.", "issues": []})
        model = AsyncMock()
        model.chat.side_effect = [clean] * 10 + ["- 10/11 reviewed; src/f10.py deferred."]
        service = ReviewService(settings, model, logging.getLogger("cov"))
        result = await service.review_pull_request(files, _pr(), manifest=manifest)
        self.assertEqual(result.coverage, "partial")
        self.assertEqual(result.recommendation, "incomplete")
        self.assertEqual(result.event, "COMMENT")
        self.assertEqual(result.deferred_paths, ["src/f10.py"])
        self.assertIn("10/11", result.body)
        self.assertIn("src/f10.py", result.body)
        self.assertNotIn("ready to merge", result.body.lower())

    def test_deletion_rename_binary_and_unsupported_classifications(self):
        changes = [
            GitHubChangedFile(
                filename="old.py",
                status="removed",
                additions=0,
                deletions=2,
                changes=2,
                patch="@@ -1,2 +0,0 @@\n-def guard():\n-    pass\n",
            ),
            GitHubChangedFile(
                filename="new_mod.py",
                previous_filename="old_mod.py",
                status="renamed",
                additions=1,
                deletions=1,
                changes=2,
                patch="@@ -1 +1 @@\n-x = 1\n+x = 2\n",
            ),
            GitHubChangedFile(
                filename="assets/logo.png",
                status="added",
                additions=0,
                deletions=0,
                changes=0,
                patch="",
            ),
            GitHubChangedFile(
                filename="docs/notes.md",
                status="modified",
                additions=1,
                deletions=1,
                changes=2,
                patch="@@ -1 +1 @@\n-a\n+b\n",
            ),
            GitHubChangedFile(
                filename="vendor/lib.py",
                status="modified",
                additions=1,
                deletions=1,
                changes=2,
                patch="@@ -1 +1 @@\n-a\n+b\n",
            ),
        ]
        manifest = build_manifest(_snapshot(), changes, _settings(exclude_patterns=("vendor/**",)))
        by_path = {f.path: f for f in manifest.files}
        self.assertEqual(by_path["old.py"].status, "eligible")
        self.assertEqual(by_path["new_mod.py"].status, "eligible")
        self.assertEqual(by_path["new_mod.py"].previous_path, "old_mod.py")
        self.assertEqual(by_path["assets/logo.png"].status, "binary")
        self.assertEqual(by_path["docs/notes.md"].status, "unsupported")
        self.assertEqual(by_path["vendor/lib.py"].status, "excluded")

    def test_large_diff_splits_on_hunk_boundaries_and_keeps_final_hunk(self):
        patch = "\n".join(
            f"@@ -{i*10},2 +{i*10},2 @@\n-old_{i} = {'a'*120}\n+new_{i} = {'b'*120}"
            for i in range(1, 6)
        )
        change = GitHubChangedFile(
            filename="big.py",
            status="modified",
            additions=5,
            deletions=5,
            changes=10,
            patch=patch,
        )
        manifest = build_manifest(_snapshot(), [change], _settings(max_patch_chars=300))
        mf = manifest.files[0]
        chunks = split_file_chunks(
            mf,
            head_content="line\n" * 60,
            base_content="line\n" * 60,
            max_patch_chars=300,
            max_context_chars=200,
        )
        self.assertGreater(len(chunks), 1)
        covered_hunk_ids = {hid for c in chunks for hid in c.hunk_ids}
        self.assertEqual(covered_hunk_ids, {h.hunk_id for h in mf.hunks})

    async def test_github_manifest_detects_mixed_snapshot_and_never_uses_head_ref(self):
        client = GitHubClient(_settings(), logging.getLogger("gh-cov"))
        try:
            client.get_pull_request = AsyncMock(
                return_value=PullRequestContext(
                    number=7, title="Coverage", html_url="", base_sha="base1", head_sha="head2", head_ref="feature"
                )
            )
            client.list_pull_request_files = AsyncMock(
                return_value=[
                    GitHubChangedFile(
                        filename="a.py",
                        status="modified",
                        additions=1,
                        deletions=1,
                        changes=2,
                        patch="@@ -1 +1 @@\n-x=1\n+x=2\n",
                    )
                ]
            )
            client.get_optional_file_content = AsyncMock(return_value="x=2\n")
            manifest, files = await client.get_review_manifest("o", "r", _pr(changed_files_count=1), "tok")
            self.assertFalse(manifest.snapshot_consistent)
            self.assertEqual(manifest.coverage_status(), "partial")
            self.assertEqual(files, [])
            for call in client.get_optional_file_content.await_args_list:
                self.assertNotEqual(call.args[3], "feature")
        finally:
            await client.aclose()


if __name__ == "__main__":
    unittest.main()
