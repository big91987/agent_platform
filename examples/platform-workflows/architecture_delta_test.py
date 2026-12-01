import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import architecture_delta
from architecture_review import compare_findings, incremental_review


class IncrementalReviewTest(unittest.TestCase):
    def test_existing_context_cannot_be_used_as_causal_change(self):
        candidate = {"snapshot": "candidate", "review_checks": [{"name": "boundary"}]}
        diff, changes = architecture_delta.number_changes({
            "src.go": "+++ header\n@@ -1,2 +1,2 @@\n unchanged()\n-old()\n+\tpassDependency()"
        })
        self.assertEqual(list(changes), ["C1", "C2"])
        finding = {
            "check": "boundary", "change_ids": ["unchanged()"],
            "disposition": "new_or_extended", "reason": "Existing call",
        }
        result = {"type": "review", "reviewed_paths": ["src.go"],
                  "blockers": [], "findings": [finding]}
        with self.assertRaisesRegex(ValueError, "causal changed line"):
            architecture_delta.validate(result, candidate, diff, changes)
        finding.update(change_ids=["C1", "C2"], reason="Introduces direct access to external storage")
        finding_with_note = {**finding, "note": "conditional; requires design review"}
        result["findings"].append(finding_with_note)
        checked, advisory = architecture_delta.validate(result, candidate, diff, changes)
        self.assertEqual(checked["finding"]["evidence"], [
            {"path": "src.go", "line": "-old()"},
            {"path": "src.go", "line": "+\tpassDependency()"},
        ])
        self.assertEqual(advisory["disposition"], "advisory")
        result["snapshot"] = "old"
        with self.assertRaisesRegex(ValueError, "did not cover"):
            architecture_delta.validate(result, candidate, diff, changes)

    def test_static_no_change_needs_no_model_and_failures_do_not_route_to_development(self):
        source = {
            "kind": "architecture-review", "snapshot": "source",
            "hashes": {"src.go": "first"}, "rules": {"findings": []}, "review_checks": [],
        }

        class Runtime:
            def git(self, *args):
                return b"@@ -0,0 +1 @@\n+newDependency()"

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with patch.object(architecture_delta, "bundle", return_value=source):
                with patch.object(architecture_delta, "review_changes") as review:
                    report = architecture_delta.inspect(root, root, root, Runtime().git, "base", compare_findings)
            self.assertFalse(report["model_called"])
            review.assert_not_called()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            candidate = {**source, "snapshot": "updated", "hashes": {"src.go": "changed"}}
            with patch.object(architecture_delta, "bundle", side_effect=[source, candidate]):
                with patch.object(architecture_delta, "review_changes", side_effect=ValueError("provider response invalid")) as review:
                    code, _, status, summary, _ = incremental_review(root, root, root, Runtime(), "base")
            self.assertEqual((code, status, summary["regressions"]), (20, "incomplete", 0))
            review.assert_called_once()
