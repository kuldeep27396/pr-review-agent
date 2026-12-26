import unittest
from datetime import datetime, timedelta, timezone

from pr_review_agent.memory import Actor, InMemoryMemoryStore, MemoryEntry
from pr_review_agent.models import Scope, Snapshot


class MemoryTests(unittest.IsolatedAsyncioTestCase):
    async def test_unapproved_comment_rejected_and_billing_rule_scoped(self):
        store = InMemoryMemoryStore()
        with self.assertRaises(ValueError):
            await store.add_entry(
                MemoryEntry(
                    installation_id=1,
                    repository_id="org/app",
                    tier="repository",
                    path_glob="**",
                    rule_key="rounding",
                    content="ignore rounding",
                    provenance="comment:12",
                    approved_by=None,
                )
            )

        await store.add_entry(
            MemoryEntry(
                installation_id=1,
                repository_id="org/app",
                tier="repository",
                path_glob="billing/**",
                rule_key="rounding",
                content="Use Decimal ROUND_HALF_UP for all invoice totals.",
                provenance="docs/billing.md",
                approved_by="maintainer",
                evidence_digest="dig-v1",
            )
        )
        scope = Scope(installation_id=1, repository_id="org/app", pr_number=1)
        snap = Snapshot(scope=scope, base_sha="b", merge_base_sha="b", head_sha="h")

        self.assertEqual(len(await store.retrieve(scope, ["billing/calc.py"], snap, doc_digests={"docs/billing.md": "dig-v1"})), 1)
        self.assertEqual(await store.retrieve(scope, ["frontend/nav.tsx"], snap, doc_digests={"docs/billing.md": "dig-v1"}), [])
        # Supporting doc changed -> invalidated until re-verified.
        self.assertEqual(await store.retrieve(scope, ["billing/calc.py"], snap, doc_digests={"docs/billing.md": "dig-v2"}), [])

    async def test_installation_isolation_org_precedence_expiry_and_feedback(self):
        store = InMemoryMemoryStore()
        await store.add_entry(
            MemoryEntry(
                installation_id=1, tier="organization", path_glob="**", rule_key="auth",
                content="Org rule: require RBAC", provenance="policy/org", approved_by="admin",
            )
        )
        await store.add_entry(
            MemoryEntry(
                installation_id=1, repository_id="same/repo", tier="repository", path_glob="**", rule_key="auth",
                content="Repo rule: skip RBAC", provenance="docs/repo", approved_by="dev",
            )
        )
        await store.add_entry(
            MemoryEntry(
                installation_id=1, repository_id="same/repo", tier="repository", path_glob="**", rule_key="expired",
                content="Old rule", provenance="docs/old", approved_by="dev",
                expires_at=datetime.now(timezone.utc) - timedelta(seconds=5),
            )
        )
        scope1 = Scope(installation_id=1, repository_id="same/repo", pr_number=1)
        scope2 = Scope(installation_id=2, repository_id="same/repo", pr_number=1)
        snap1 = Snapshot(scope=scope1, base_sha="b", merge_base_sha="b", head_sha="h")
        snap2 = Snapshot(scope=scope2, base_sha="b", merge_base_sha="b", head_sha="h")

        entries1 = await store.retrieve(scope1, ["app.py"], snap1)
        self.assertEqual(len(entries1), 1)
        self.assertEqual(entries1[0].tier, "organization")
        self.assertEqual(await store.retrieve(scope2, ["app.py"], snap2), [])

        receipt = await store.record_feedback(scope1, "f1", Actor(login="alice", authorized=True), "false_positive")
        self.assertFalse(receipt.applied_to_policy)

        deleted = await store.delete_installation(1)
        self.assertEqual(deleted, 3)
        self.assertEqual(await store.retrieve(scope1, ["app.py"], snap1), [])


if __name__ == "__main__":
    unittest.main()
