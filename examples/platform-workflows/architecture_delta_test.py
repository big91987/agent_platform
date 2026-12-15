import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import architecture_delta
from architecture_review import (
    compare_findings,
    incremental_review,
    previous_model_pass,
    rework_handoff,
    verified_review_findings,
)


class IncrementalReviewTest(unittest.TestCase):
    def test_collects_full_local_inputs_for_a_large_incremental_review(self):
        tool_source = Path(__file__).resolve().parents[1] / "arch-template" / "tool"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            tool, checkout = root / "tool", root / "project"
            tool.mkdir()
            (tool / "archcheck.py").write_text(
                f"import sys\nsys.path.insert(0, {str(tool_source)!r})\n"
                "from archcheck.cli import main\nraise SystemExit(main())\n"
            )
            (checkout / "src").mkdir(parents=True)
            (checkout / "go.mod").write_text("module example.test/large-review\n")
            (checkout / "architecture.json").write_text(
                json.dumps(
                    {
                        "source_roots": ["src"],
                        "languages": ["go"],
                        "modules": [{"name": "src", "paths": ["src/*.go"]}],
                    }
                )
            )
            text = "package src\n/*" + ("context " * 275_000) + "*/\n"
            (checkout / "src/source.go").write_text(text)

            with patch.dict(os.environ, {"GOCACHE": str(root / "go-cache")}):
                snapshot = architecture_delta.bundle(tool, checkout)

        self.assertEqual(snapshot["kind"], "architecture-review")
        self.assertEqual(snapshot["sources"]["src/source.go"], text)

    def test_review_scope_changes_with_architecture_input_and_not_rework_prose(self):
        baseline = {
            "kind": "architecture-review",
            "snapshot": "base",
            "hashes": {},
            "rules": {"findings": []},
            "review_checks": [],
        }
        candidate = {
            **baseline,
            "snapshot": "candidate",
            "hashes": {"src.go": "changed"},
        }

        def git(*args):
            return b"@@ -0,0 +1 @@\n+newDependency()" if "diff" in args else b""

        def inspect(snapshot, handoff=None, prior=None, engine="reviewer1"):
            with (
                tempfile.TemporaryDirectory() as temporary,
                patch.object(
                    architecture_delta, "bundle", side_effect=[baseline, snapshot]
                ),
                patch.object(
                    architecture_delta,
                    "review_changes",
                    return_value={
                        "reviewed_paths": ["src.go"],
                        "findings": [],
                        "blockers": [],
                    },
                ) as model,
            ):
                root = Path(temporary)
                report = architecture_delta.inspect(
                    root,
                    root,
                    root,
                    git,
                    "base",
                    compare_findings,
                    handoff=handoff,
                    model_identity=engine,
                    prior_model_pass=prior,
                )
                self.assertEqual(
                    json.loads((root / "architecture-disposition.json").read_text()),
                    report,
                )
                return report, model.call_count

        first, calls = inspect(
            candidate, {"review_seq": 3, "summary": "Compare with main."}
        )
        self.assertEqual(calls, 1)
        prior = (4, first["model_scope_sha256"])
        same, calls = inspect(candidate, prior=prior)
        self.assertEqual(calls, 0)
        self.assertEqual(same["model_reused_from"], 4)
        self.assertEqual(same["model_scope_sha256"], first["model_scope_sha256"])
        for snapshot, engine in (
            ({**candidate, "review_checks": [{"name": "dependency"}]}, "reviewer1"),
            ({**candidate, "hashes": {"src.go": "different"}}, "reviewer1"),
            (candidate, "reviewer2"),
        ):
            with self.subTest(snapshot=snapshot, engine=engine):
                changed, calls = inspect(snapshot, prior=prior, engine=engine)
                self.assertEqual(calls, 1)
                self.assertNotEqual(changed["model_scope_sha256"], prior[1])
                self.assertNotIn("model_reused_from", changed)

    def test_reuse_requires_the_latest_pass_and_attested_original_model_execution(self):
        scope = "a" * 64
        clean = {
            "source_unchanged": True,
            "review_mode": "incremental",
            "exit_code": 0,
            "architecture_model_status": "no_findings",
            "tool_exit_codes": {"archcheck": 0},
            "regressions": 0,
            "unresolved": 0,
            "errors": [],
            "model_scope_sha256": scope,
        }

        def step(seq, summary, **failure):
            return {
                "seq": seq,
                "node_id": "code_review",
                "status": "completed",
                "result": {"route": "next"},
                "connector_receipt": {
                    "kind": "command",
                    "exit_code": 0,
                    "log": {"truncated": False},
                    "output": json.dumps({**clean, **summary}),
                    **failure,
                },
            }

        actual = step(
            4, {"model_called": True, "model_batches": {"planned": 1, "completed": 1}}
        )
        reused = step(6, {"model_called": False, "model_reused_from": 4})
        self.assertEqual(previous_model_pass([actual]), (4, scope))
        self.assertEqual(previous_model_pass([actual, reused]), (4, scope))
        self.assertIsNone(previous_model_pass([reused]))
        self.assertIsNone(previous_model_pass([actual, step(6, {}, exit_code=10)]))
        self.assertIsNone(
            previous_model_pass([actual, step(6, {}, log={"truncated": True})])
        )
        self.assertIsNone(
            previous_model_pass([actual, step(6, {"source_unchanged": False})])
        )
        self.assertIsNone(
            previous_model_pass([actual, step(6, {"model_scope_sha256": None})])
        )

    def test_single_batch_receives_project_module_declaration(self):
        policy = '{"modules":[{"name":"reports","paths":["internal/reports/*.go"]}]}'
        request = architecture_delta.review_request(
            {
                "snapshot": "candidate",
                "review_checks": [],
                "config": "architecture.json",
                "sources": {"architecture.json": policy},
            },
            {"internal/reports/export.go": "[C1] +package reports"},
        )
        self.assertEqual(
            request["architecture_declaration"], {"architecture.json": policy}
        )

    def test_module_assignment_regression_returns_verified_candidate_feedback(self):
        baseline = {
            "kind": "architecture-review",
            "snapshot": "base",
            "hashes": {},
            "rules": {"findings": []},
        }
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            candidate = root / "candidate"
            candidate.mkdir()
            output = candidate / "harness-output"
            output.mkdir()
            (candidate / "new.js").write_text("void 0;")
            (root / "archcheck.py").write_text(
                "import json, pathlib, sys\n"
                "if (pathlib.Path(sys.argv[-1]) / 'new.js').is_file():\n"
                "    print(json.dumps({'status': 'incomplete', 'model_review': {'status': 'not_run'}, "
                "'errors': ['source must belong to exactly one module: new.js ([])']}))\n"
                "    sys.exit(2)\n"
                f"print(json.dumps({baseline!r}))\n"
            )
            repo = SimpleNamespace(git=lambda *args: b"")
            with patch.object(architecture_delta, "review_changes") as model:
                code, exit_code, status, evidence, errors = incremental_review(
                    root, candidate, output, repo, "base"
                )
                model.assert_not_called()
            self.assertEqual((code, exit_code, status), (10, 2, "not_run"))
            self.assertIn("new.js", " ".join(errors))
            summary = dict(
                evidence,
                exit_code=code,
                tool_exit_codes={"archcheck": exit_code},
                architecture_model_status=status,
                source_unchanged=True,
                base="a" * 40,
                candidate="b" * 40,
                source_inventory_sha256="c" * 64,
            )
            self.assertTrue(verified_review_findings(summary))
            self.assertFalse(
                verified_review_findings(
                    dict(summary, module_assignment_path="../secret")
                )
            )
            report = json.loads(
                (output / "architecture/latest-report.json").read_text()
            )
            self.assertEqual(report["findings"][0]["finding"]["source"], "new.js")
            self.assertTrue((output / "architecture-disposition.json").is_file())

            (root / "baseline").mkdir()
            (root / "baseline/new.js").write_text("void 0;")
            self.assertEqual(
                incremental_review(root, candidate, output, repo, "base")[0], 20
            )

    def test_retries_a_blocked_diff_with_matching_frozen_source_context(self):
        baseline = {
            "kind": "architecture-review",
            "snapshot": "base",
            "hashes": {},
            "rules": {"findings": []},
            "review_checks": [],
        }
        candidate = {
            **baseline,
            "snapshot": "candidate",
            "hashes": {"admit.go": "changed"},
            "sources": {
                "routing.go": "type routeSnapshot struct {\n\tModel RouteModel\n}",
                "unrelated.go": "func unrelated() {}",
            },
        }
        blocked = {
            "reviewed_paths": ["admit.go"],
            "findings": [],
            "blockers": [
                "The diff does not show how routeSnapshot.Model.Kind is populated."
            ],
        }
        requests = []

        def git(*args):
            return (
                b"@@ -0,0 +1 @@\n+if snapshot.Model.Kind == embedding {}"
                if "diff" in args
                else b""
            )

        def review(tool, source, batch):
            requests.append(architecture_delta.review_request(source, batch))
            if len(requests) == 1:
                return blocked
            return {"reviewed_paths": ["admit.go"], "findings": [], "blockers": []}

        with (
            tempfile.TemporaryDirectory() as temporary,
            patch.object(
                architecture_delta, "bundle", side_effect=[baseline, candidate]
            ),
            patch.object(architecture_delta, "review_changes", side_effect=review),
        ):
            root = Path(temporary)
            report = architecture_delta.inspect(
                root, root, root, git, "base", compare_findings
            )
        self.assertNotIn("error", report)
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[0]["diffs"], requests[1]["diffs"])
        excerpts = requests[1]["candidate_context"]["source_excerpts"]
        self.assertEqual(
            excerpts,
            [
                {
                    "path": "routing.go",
                    "start": 1,
                    "source": candidate["sources"]["routing.go"],
                }
            ],
        )
        self.assertEqual(report["model_batches"][0]["response"], blocked)
        self.assertEqual(report["model_batches"][0]["status"], "complete")

    def test_rechecks_original_diff_with_rework_evidence_and_corrects_missing_coverage_once(
        self,
    ):
        baseline = {
            "kind": "architecture-review",
            "snapshot": "base",
            "hashes": {},
            "rules": {"findings": []},
            "review_checks": [],
        }
        candidate = {
            **baseline,
            "snapshot": "candidate",
            "hashes": {"src.go": "changed"},
        }
        responses = [
            {"findings": [], "blockers": []},
            {"reviewed_paths": ["src.go"], "findings": [], "blockers": []},
        ]
        requests = []

        def git(*args):
            return b"@@ -0,0 +1 @@\n+newDependency()" if "diff" in args else b""

        def review(tool, source, batch):
            requests.append(architecture_delta.review_request(source, batch))
            return responses[len(requests) - 1]

        with (
            tempfile.TemporaryDirectory() as temporary,
            patch.object(
                architecture_delta, "bundle", side_effect=[baseline, candidate]
            ),
            patch.object(architecture_delta, "review_changes", side_effect=review),
        ):
            root = Path(temporary)
            report = architecture_delta.inspect(
                root,
                root,
                root,
                git,
                "base",
                compare_findings,
                handoff={"review_seq": 3, "summary": "Compare the original helper."},
            )
        self.assertNotIn("error", report)
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[0]["rework_evidence"]["review_seq"], 3)
        self.assertEqual(requests[0]["diffs"], requests[1]["diffs"])
        self.assertIn("response_correction", requests[1])
        self.assertEqual(report["model_batches"][0]["response"], responses[0])
        self.assertEqual(report["model_batches"][0]["corrected_response"], responses[1])

    def test_rework_evidence_requires_a_completed_handoff_after_findings(self):
        review = {
            "seq": 3,
            "node_id": "code_review",
            "status": "completed",
            "connector_receipt": {"exit_code": 10, "log": {"truncated": False}},
        }
        development = {
            "seq": 4,
            "node_id": "development",
            "status": "completed",
            "result": {"route": "next", "summary": "Compare with main."},
        }
        failed = {"seq": 6, "node_id": "code_review", "status": "failed"}
        self.assertIsNone(rework_handoff([development]))
        self.assertEqual(
            rework_handoff([review, development, failed]),
            {"review_seq": 3, "summary": "Compare with main."},
        )

    def test_bad_causal_evidence_gets_one_strict_recheck_on_the_same_diff(self):
        baseline = {
            "kind": "architecture-review",
            "snapshot": "base",
            "hashes": {},
            "rules": {"findings": []},
            "review_checks": [{"name": "boundary"}],
        }
        candidate = {
            **baseline,
            "snapshot": "candidate",
            "hashes": {"src.go": "changed"},
        }
        invalid = {
            "reviewed_paths": ["src.go"],
            "blockers": [],
            "findings": [
                {
                    "check": "boundary",
                    "change_ids": ["C17"],
                    "disposition": "new_or_extended",
                    "reason": "The new call crosses an existing boundary.",
                }
            ],
        }
        valid = {
            **invalid,
            "findings": [{**invalid["findings"][0], "change_ids": ["C1"]}],
        }

        class Runtime:
            def git(self, *args):
                return b"@@ -0,0 +1 @@\n+crossBoundary()" if "diff" in args else b""

        for corrected, expected_code in ((valid, 10), (invalid, 20)):
            with self.subTest(expected_code=expected_code):
                requests = []

                def review(tool, source, batch):
                    requests.append(architecture_delta.review_request(source, batch))
                    return invalid if len(requests) == 1 else corrected

                with (
                    tempfile.TemporaryDirectory() as temporary,
                    patch.object(
                        architecture_delta, "bundle", side_effect=[baseline, candidate]
                    ),
                    patch.object(
                        architecture_delta, "review_changes", side_effect=review
                    ),
                ):
                    root = Path(temporary)
                    code, _, _, summary, _ = incremental_review(
                        root, root, root, Runtime(), "base"
                    )
                    report = json.loads(
                        (root / "architecture/latest-report.json").read_text()
                    )

                self.assertEqual(code, expected_code)
                self.assertEqual(len(requests), 2)
                self.assertEqual(requests[0]["diffs"], requests[1]["diffs"])
                self.assertIn("response_correction", requests[1])
                batch = report["model_batches"][0]
                self.assertEqual(batch["response"], invalid)
                self.assertEqual(batch["corrected_response"], corrected)
                self.assertEqual(summary["regressions"], int(corrected == valid))
                self.assertEqual(summary["unresolved"], int(corrected == invalid))

    def test_contradictory_verdict_rechecks_same_diff_and_preserves_real_finding(self):
        baseline = {
            "kind": "architecture-review",
            "snapshot": "base",
            "hashes": {},
            "rules": {"findings": []},
            "review_checks": [{"name": "boundary"}],
        }
        candidate = {
            **baseline,
            "snapshot": "candidate",
            "hashes": {"src.go": "changed"},
        }
        actual = {
            "check": "boundary",
            "change_ids": ["C1"],
            "disposition": "new_or_extended",
            "reason": "The new call crosses the storage boundary.",
        }
        contradictory = {
            "check": "boundary",
            "change_ids": ["C2"],
            "disposition": "new_or_extended",
            "reason": "The transport constraint is not violated. Not raising as a finding: "
            "the contract permits feature-local state.",
        }
        response = {
            "reviewed_paths": ["src.go"],
            "blockers": [],
            "findings": [actual, contradictory],
        }
        corrected = {**response, "findings": [actual]}

        def git(*args):
            return (
                b"@@ -0,0 +1,2 @@\n+crossBoundary()\n+showLocalLabel()"
                if "diff" in args
                else b""
            )

        for second, unresolved in ((corrected, False), (response, True)):
            with self.subTest(unresolved=unresolved):
                requests = []

                def review(tool, source, batch):
                    requests.append(architecture_delta.review_request(source, batch))
                    return response if len(requests) == 1 else second

                with (
                    tempfile.TemporaryDirectory() as temporary,
                    patch.object(
                        architecture_delta, "bundle", side_effect=[baseline, candidate]
                    ),
                    patch.object(
                        architecture_delta, "review_changes", side_effect=review
                    ),
                ):
                    root = Path(temporary)
                    report = architecture_delta.inspect(
                        root, root, root, git, "base", compare_findings
                    )

                self.assertEqual(len(requests), 2)
                self.assertEqual(requests[0]["diffs"], requests[1]["diffs"])
                self.assertEqual(report["model_batches"][0]["response"], response)
                self.assertEqual(
                    report["model_batches"][0]["corrected_response"], second
                )
                if unresolved:
                    self.assertEqual(report["model_batches"][0]["status"], "incomplete")
                    self.assertIn("error", report)
                else:
                    self.assertEqual(report["model_batches"][0]["status"], "complete")
                    self.assertNotIn("error", report)
                    self.assertEqual(
                        [row["finding"]["reason"] for row in report["findings"]],
                        [actual["reason"]],
                    )

    def test_known_large_context_keeps_related_changes_in_one_request(self):
        candidate = {"snapshot": "candidate", "review_checks": []}
        changes = {
            "app.ts": "@@ -0,0 +1 @@\n+" + "x" * 100_000,
            "shared.ts": "@@ -0,0 +1 @@\n+" + "y" * 100_000,
        }
        with patch.dict(
            os.environ,
            {
                "CODE_REVIEW_URL": "https://api.deepseek.com/chat/completions",
                "CODE_REVIEW_MODEL": "deepseek-flash",
            },
        ):
            batches = architecture_delta.review_batches(candidate, changes)
            self.assertEqual(len(batches), 1)
            self.assertEqual(batches[0], changes)
        with patch.dict(
            os.environ,
            {
                "CODE_REVIEW_URL": "https://other.example/chat/completions",
                "CODE_REVIEW_MODEL": "deepseek-flash",
            },
        ):
            self.assertEqual(
                len(architecture_delta.review_batches(candidate, changes)), 2
            )

    def test_large_diffs_review_every_line_within_request_limit(self):
        source = {
            "kind": "architecture-review",
            "snapshot": "source",
            "hashes": {},
            "rules": {"findings": []},
            "review_checks": [],
        }
        candidate = {
            **source,
            "snapshot": "candidate",
            "hashes": {"go.mod": "a", "package-lock.json": "b"},
            "config": "architecture.json",
            "sources": {
                "architecture.json": '{"modules":[]}',
                "docs/design.md": "React owns the console.",
            },
            "coverage": {"context": ["docs/design.md"]},
            "facts": {"dependencies": [{"source": "main.tsx", "target": "app.tsx"}]},
        }
        inputs = {
            "go.mod": "@@ -0,0 +1 @@\n+module example.com/project",
            "package-lock.json": "@@ -0,0 +1,100 @@\n"
            + "\n".join("+" + "库" * 55 for _ in range(100)),
        }
        requests = []

        def git(*args):
            return inputs[args[-1]].encode() if "diff" in args else b""

        def model(tool, candidate, batch):
            request = architecture_delta.review_request(candidate, batch)
            self.assertLessEqual(
                len(json.dumps(request, ensure_ascii=False).encode()), 8000
            )
            self.assertEqual(
                request["candidate_context"]["changes"],
                {"go.mod": "added", "package-lock.json": "added"},
            )
            self.assertEqual(
                request["candidate_context"]["internal_dependencies"],
                [["main.tsx", "app.tsx"]],
            )
            self.assertEqual(
                request["candidate_context"]["documents"]["docs/design.md"],
                "React owns the console.",
            )
            requests.append(batch)
            return {"reviewed_paths": list(batch), "blockers": [], "findings": []}

        with (
            tempfile.TemporaryDirectory() as temp,
            patch.object(architecture_delta, "REQUEST_LIMIT", 8000, create=True),
            patch.object(architecture_delta, "bundle", side_effect=[source, candidate]),
            patch.object(architecture_delta, "review_changes", side_effect=model),
        ):
            root = Path(temp)
            report = architecture_delta.inspect(
                root, root, root, git, "base", compare_findings
            )

        self.assertNotIn("error", report)
        self.assertGreater(len(requests), 2)
        self.assertEqual(len(report["model_batches"]), len(requests))
        reconstructed = {name: [] for name in inputs}
        for request in requests:
            for name, patch_text in request.items():
                reconstructed[name].append(patch_text)
        actual = {name: "\n".join(parts) for name, parts in reconstructed.items()}
        self.assertEqual(actual, architecture_delta.number_changes(inputs)[0])

    def test_go_architecture_finding_needs_more_than_explanatory_comments(self):
        candidate = {"snapshot": "candidate", "review_checks": [{"name": "boundary"}]}
        diff, changes = architecture_delta.number_changes(
            {
                "src.go": "@@ -1 +1,3 @@\n-// Previous explanation.\n"
                "+// Explains the shared boundary.\n+callOtherModule()\n+//go:embed behavior.json",
            }
        )
        finding = {
            "check": "boundary",
            "disposition": "new_or_extended",
            "reason": "Changes a boundary",
        }
        result = {"reviewed_paths": ["src.go"], "blockers": [], "findings": [finding]}
        for ids in (["C2"], ["C1", "C2"]):
            with (
                self.subTest(ids=ids),
                self.assertRaisesRegex(ValueError, "only explanatory Go comments"),
            ):
                finding["change_ids"] = ids
                architecture_delta.validate(result, candidate, diff, changes)
        for ids in (["C2", "C3"], ["C4"]):
            with self.subTest(ids=ids):
                finding["change_ids"] = ids
                (checked,) = architecture_delta.validate(
                    result, candidate, diff, changes
                )
                self.assertEqual(
                    checked["finding"]["evidence"],
                    [changes[identifier] for identifier in ids],
                )

    def test_model_cannot_cite_a_changed_line_from_another_batch(self):
        candidate = {"snapshot": "candidate", "review_checks": [{"name": "boundary"}]}
        diff, changes = architecture_delta.number_changes(
            {
                "one.go": "@@ -0,0 +1 @@\n+one()",
                "two.go": "@@ -0,0 +1 @@\n+two()",
            }
        )
        result = {
            "reviewed_paths": ["one.go"],
            "blockers": [],
            "findings": [
                {
                    "check": "boundary",
                    "change_ids": ["C2"],
                    "disposition": "worsened",
                    "reason": "Wrong batch",
                }
            ],
        }
        with self.assertRaisesRegex(ValueError, "causal changed line"):
            architecture_delta.validate(
                result, candidate, {"one.go": diff["one.go"]}, changes
            )

    def test_failed_later_batch_retains_partial_review_without_passing(self):
        source = {
            "kind": "architecture-review",
            "snapshot": "source",
            "hashes": {},
            "rules": {"findings": []},
            "review_checks": [],
        }
        candidate = {
            **source,
            "snapshot": "candidate",
            "hashes": {"one.go": "a", "two.go": "b"},
        }

        class Runtime:
            def git(self, *args):
                return ("@@ -0,0 +1 @@\n+" + "x" * 4200).encode()

        accepted = {"reviewed_paths": ["one.go"], "blockers": [], "findings": []}
        with (
            tempfile.TemporaryDirectory() as temp,
            patch.object(architecture_delta, "REQUEST_LIMIT", 8000),
            patch.object(architecture_delta, "bundle", side_effect=[source, candidate]),
            patch.object(
                architecture_delta,
                "review_changes",
                side_effect=[accepted, ValueError("provider response invalid")],
            ) as model,
        ):
            root = Path(temp)
            code, _, status, summary, errors = incremental_review(
                root, root, root, Runtime(), "base"
            )
            report = json.loads((root / "architecture/latest-report.json").read_text())

        self.assertEqual((code, status, summary["regressions"]), (20, "incomplete", 0))
        self.assertEqual(errors, ["provider response invalid"])
        self.assertEqual(model.call_count, 2)
        self.assertEqual(
            [batch["status"] for batch in report["model_batches"]],
            ["complete", "incomplete"],
        )

    def test_existing_context_cannot_be_used_as_causal_change(self):
        candidate = {"snapshot": "candidate", "review_checks": [{"name": "boundary"}]}
        diff, changes = architecture_delta.number_changes(
            {
                "src.go": "+++ header\n@@ -1,2 +1,2 @@\n unchanged()\n-old()\n+\tpassDependency()"
            }
        )
        self.assertEqual(list(changes), ["C1", "C2"])
        finding = {
            "check": "boundary",
            "change_ids": ["unchanged()"],
            "disposition": "new_or_extended",
            "reason": "Existing call",
        }
        result = {
            "type": "review",
            "reviewed_paths": ["src.go"],
            "blockers": [],
            "findings": [finding],
        }
        with self.assertRaisesRegex(ValueError, "causal changed line"):
            architecture_delta.validate(result, candidate, diff, changes)
        finding.update(
            change_ids=["C1", "C2"],
            reason="Introduces direct access to external storage",
        )
        finding_with_note = {**finding, "note": "conditional; requires design review"}
        result["findings"].append(finding_with_note)
        checked, advisory = architecture_delta.validate(
            result, candidate, diff, changes
        )
        self.assertEqual(
            checked["finding"]["evidence"],
            [
                {"path": "src.go", "line": "-old()"},
                {"path": "src.go", "line": "+\tpassDependency()"},
            ],
        )
        self.assertEqual(advisory["disposition"], "advisory")
        result["snapshot"] = "old"
        with self.assertRaisesRegex(ValueError, "did not cover"):
            architecture_delta.validate(result, candidate, diff, changes)

    def test_static_no_change_needs_no_model_and_failures_do_not_route_to_development(
        self,
    ):
        source = {
            "kind": "architecture-review",
            "snapshot": "source",
            "hashes": {"src.go": "first"},
            "rules": {"findings": []},
            "review_checks": [],
        }

        class Runtime:
            def git(self, *args):
                return b"@@ -0,0 +1 @@\n+newDependency()"

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with patch.object(architecture_delta, "bundle", return_value=source):
                with patch.object(architecture_delta, "review_changes") as review:
                    report = architecture_delta.inspect(
                        root, root, root, Runtime().git, "base", compare_findings
                    )
            self.assertFalse(report["model_called"])
            review.assert_not_called()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            candidate = {
                **source,
                "snapshot": "updated",
                "hashes": {"src.go": "changed"},
            }
            with patch.object(
                architecture_delta, "bundle", side_effect=[source, candidate]
            ):
                with patch.object(
                    architecture_delta,
                    "review_changes",
                    side_effect=ValueError("provider response invalid"),
                ) as review:
                    code, _, status, summary, _ = incremental_review(
                        root, root, root, Runtime(), "base"
                    )
            self.assertEqual(
                (code, status, summary["regressions"]), (20, "incomplete", 0)
            )
            review.assert_called_once()
