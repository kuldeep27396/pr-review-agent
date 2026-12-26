import unittest

from pr_review_agent.impact import detect_changed_symbols, plan_context
from pr_review_agent.models import Scope, Snapshot
from pr_review_agent.source import ScopedSourceError, ScopedSourceReader


def _snapshot() -> Snapshot:
    return Snapshot(
        scope=Scope(installation_id=1, repository_id="owner/repo", pr_number=7),
        base_sha="base1",
        merge_base_sha="base1",
        head_sha="head1",
    )


class SourceToolsTests(unittest.TestCase):
    def test_paired_caller_includes_changed_definition_and_caller(self):
        snap = _snapshot()
        base = {
            "calc.py": "def total():\n    return 10\n",
            "invoice.py": "from calc import total\namount = total() + 2\n",
            "tests/test_calc.py": "from calc import total\ndef test_total():\n    assert total() == 10\n",
        }
        head = {
            "calc.py": "def total():\n    return (10, 0)\n",
            "invoice.py": "from calc import total\namount = total() + 2\n",
            "tests/test_calc.py": "from calc import total\ndef test_total():\n    assert total() == 10\n",
        }
        reader = ScopedSourceReader(snap, {"base1": base, "head1": head})
        changed, removed, has_iface = detect_changed_symbols("calc.py", base["calc.py"], head["calc.py"])
        self.assertTrue(has_iface)
        self.assertEqual(removed, [])
        bundle = plan_context(snap, changed, reader=reader)
        paths = {ref.path for ref in bundle.evidence_refs}
        self.assertIn("calc.py", paths)
        self.assertIn("invoice.py", paths)
        self.assertIn("tests/test_calc.py", paths)
        self.assertTrue(bundle.has_caller_impact)

    def test_removed_function_detected_and_old_implementation_preserved(self):
        snap = _snapshot()
        base = {"guard.py": "def require_admin(u):\n    return u.is_admin\n", "api.py": "from guard import require_admin\nrequire_admin(user)\n"}
        head = {"api.py": "from guard import require_admin\nrequire_admin(user)\n"}
        reader = ScopedSourceReader(snap, {"base1": base, "head1": head})
        changed, removed, has_iface = detect_changed_symbols("guard.py", base["guard.py"], None)
        self.assertTrue(has_iface)
        self.assertEqual(len(removed), 1)
        bundle = plan_context(snap, removed, reader=reader)
        self.assertTrue(any(s.relationship == "old_implementation" and s.evidence_ref.path == "guard.py" for s in bundle.slices))
        self.assertTrue(any(s.relationship == "caller" and s.evidence_ref.path == "api.py" for s in bundle.slices))

    def test_nested_exclusion_and_out_of_snapshot_revision_blocked(self):
        snap = _snapshot()
        reader = ScopedSourceReader(
            snap,
            {"head1": {"vendor/tools/x.py": "secret = 1\n", "src/app.py": "x = 1\n"}, "other_rev": {"src/app.py": "x = 2\n"}},
            exclude_patterns=("vendor/**",),
        )
        with self.assertRaises(ScopedSourceError):
            reader.read_lines("other_rev", "src/app.py", 1, 1)
        with self.assertRaises(ScopedSourceError):
            reader.read_lines("head1", "vendor/tools/x.py", 1, 1)
        with self.assertRaises(ScopedSourceError):
            reader.read_lines("head1", "../../etc/passwd", 1, 1)
        self.assertEqual(reader.find_references("head1", "secret"), [])

    def test_reexport_and_unresolved_import_reported(self):
        snap = _snapshot()
        head = {
            "pkg/core.py": "def compute():\n    return 1\n",
            "pkg/__init__.py": "from .core import compute\n",
            "consumer.py": "from missing_mod import *\nfrom pkg import compute as c\nc()\n",
        }
        reader = ScopedSourceReader(snap, {"head1": head})
        callers, unresolved = reader.find_callers("head1", "compute", defining_path="pkg/core.py")
        self.assertTrue(any(h.evidence_ref.path == "consumer.py" for h in callers))
        self.assertTrue(any("missing_mod" in u for u in unresolved))


if __name__ == "__main__":
    unittest.main()
