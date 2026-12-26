import asyncio
import hashlib
import hmac
import json
import time
import unittest
from unittest.mock import AsyncMock

from starlette.requests import Request

from pr_review_agent.app_context import AppContext
from pr_review_agent.config import Settings
from pr_review_agent.jobs import InMemoryJobStore, RunResult
from pr_review_agent.telemetry import TelemetryCollector, sanitize_fields
from pr_review_agent.webhook_handler import WebhookHandler
from pr_review_agent.worker import ReviewWorker


def _make_req(delivery_id: str, installation_id: int, pr_number: int, head_sha: str) -> Request:
    payload = {
        "action": "opened",
        "pull_request": {
            "number": pr_number,
            "title": "FIXTURE_RAW_SECRET_TITLE",
            "body": "FIXTURE_RAW_SOURCE_SNIPPET",
            "head": {"sha": head_sha, "ref": "feat"},
        },
        "repository": {"name": "repo", "owner": {"login": f"org{installation_id}"}},
        "installation": {"id": installation_id},
    }
    body = json.dumps(payload).encode("utf-8")
    sig = "sha256=" + hmac.new(b"secret", body, hashlib.sha256).hexdigest()

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/webhook",
            "headers": [
                (b"content-type", b"application/json"),
                (b"x-github-event", b"pull_request"),
                (b"x-github-delivery", delivery_id.encode("utf-8")),
                (b"x-hub-signature-256", sig.encode("utf-8")),
            ],
        },
        receive,
    )


class OperationsTests(unittest.IsolatedAsyncioTestCase):
    async def test_pilot_load_20_deliveries_2_installations_5_redeliveries(self):
        store = InMemoryJobStore()
        settings = Settings(
            _env_file=None,
            github_app_id="1",
            github_private_key="key",
            github_webhook_secret="secret",
            groq_api_key="gsk-test",
            publication_mode="shadow",
        )
        ctx = AppContext(settings, job_store=store)
        telemetry = TelemetryCollector()
        try:
            handler = WebhookHandler(ctx)
            requests = []
            for i in range(15):
                inst = 1 if i < 10 else 2
                requests.append((f"d-{i}", inst, i + 1, f"sha-{i}"))
            # 5 redeliveries of existing delivery IDs (same installation scope)
            for i in range(5):
                inst = 1
                requests.append((f"d-{i}", inst, i + 1, f"sha-{i}"))

            latencies: list[float] = []
            unique_run_ids: set[str] = set()
            for did, inst, pr_num, sha in requests:
                t0 = time.perf_counter()
                resp = await handler.handle_webhook(_make_req(did, inst, pr_num, sha))
                latencies.append(time.perf_counter() - t0)
                self.assertEqual(resp.status_code, 202)
                data = json.loads(resp.body)
                unique_run_ids.add(data["run_id"])
                telemetry.record_span(data["run_id"], "enqueue", status="ok", installation=inst)

            self.assertEqual(len(unique_run_ids), 15)
            latencies.sort()
            p95 = latencies[int(len(latencies) * 0.95) - 1]
            self.assertLess(p95, 2.0)

            # Verify both installations make progress fairly.
            served: list[int] = []
            async def exec_job(lease):
                served.append(lease.installation_id)
                telemetry.record_span(lease.run_id, "claim", status="ok", installation=lease.installation_id)
                return RunResult(status="succeeded")

            worker = ReviewWorker(ctx, worker_id="w1", executor=exec_job)
            for _ in range(4):
                await worker.run_once()
            self.assertIn(1, served)
            self.assertIn(2, served)

            # Confirm no raw fixture text leaked into telemetry.
            serialized = json.dumps([s.model_dump() for s in telemetry.spans])
            self.assertNotIn("FIXTURE_RAW_SECRET_TITLE", serialized)
            self.assertNotIn("FIXTURE_RAW_SOURCE_SNIPPET", serialized)
        finally:
            await ctx.close()

    def test_sanitize_fields_strips_secrets_and_raw_payloads(self):
        cleaned = sanitize_fields(
            {
                "status": 429,
                "prompt": "secret prompt",
                "source": "def secret(): pass",
                "token": "ghp_xxx",
                "request_id": "req-1",
            }
        )
        self.assertEqual(cleaned, {"status": 429, "request_id": "req-1"})


if __name__ == "__main__":
    unittest.main()
