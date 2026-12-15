import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import architecture_review
from architecture_review import (
    decision,
    expose_artifacts,
    load_candidate_runtime,
    prepared_head,
)
from asset_snapshot import (
    PARSERS,
    prepare_arch_parsers,
    snapshot,
    snapshot_arch,
    tree_digest,
)
from claude_profile import configure, role_skills
from repository import ReviewedSourceChanged, git, task_docs, verify_reviewed_tree


class ClaudeProfileTest(unittest.TestCase):
    def test_legacy_browser_recheck_reads_latest_failed_gate_while_new_graph_hands_off_to_tests(
        self,
    ):
        from repository import failed_regression_for_recheck

        graph = json.loads(
            Path(__file__).with_name("software-delivery.json").read_text()
        )
        configured = configure(graph)
        routes = {(e["source"], e["route"]): e["target"] for e in configured["edges"]}
        self.assertEqual(routes["development", "next"], "tests")
        self.assertEqual(routes["tests", "next"], "code_review")
        self.assertNotIn(
            "browser_recheck", [node["id"] for node in configured["nodes"]]
        )

        failed = {
            "node_id": "tests",
            "seq": 6,
            "status": "completed",
            "result": {"route": "failed"},
            "connector_receipt": {
                "kind": "command",
                "exit_code": 2,
                "log": {"truncated": False},
                "output": "failure\n",
            },
        }
        self.assertEqual(
            failed_regression_for_recheck({"previous_results": [failed]}),
            (6, "failure\n"),
        )
        passed = {**failed, "seq": 8, "result": {"route": "next"}}
        for steps in ([], [failed, passed]):
            with self.assertRaises(ValueError):
                failed_regression_for_recheck({"previous_results": steps})

    def test_architecture_disposition_preserves_baseline_and_routes_regressions(self):
        anchor = {"path": "app.go", "quote": "badDependency()"}
        existing = {"checks": ["imports"], "severity": "medium", "evidence": [anchor]}
        worse = dict(existing, severity="high")
        new = dict(existing, evidence=[{"path": "app.go", "quote": "newDependency()"}])
        unknown = dict(existing, checks=["different-check"])
        bundle = {
            "sources": {"app.go": "badDependency()"},
            "review_checks": [{"name": "imports", "requirement": "Own dependencies"}],
            "rules": {"findings": []},
        }
        report = {"model_review": {"findings": [existing, worse, new, unknown]}}
        self.assertTrue(hasattr(architecture_review, "compare_findings"))
        counts = architecture_review.compare_findings(
            bundle,
            {**bundle, "sources": {"app.go": "badDependency(); newDependency()"}},
            report,
            {"model_review": {"findings": [existing]}},
        )
        self.assertEqual(
            [x["disposition"] for x in counts],
            ["existing", "worsened", "new_or_extended", "unresolved"],
        )
        self.assertTrue(
            all(
                x["disposition"] == "existing"
                for x in architecture_review.compare_findings(bundle, bundle, report)
            )
        )

    def test_extra_citation_on_baseline_finding_requires_causal_comparison(self):
        original = {
            "checks": ["frontend"],
            "severity": "medium",
            "evidence": [
                {"path": "app.js", "quote": "const state = {}"},
                {"path": "app.js", "quote": "function render() {}"},
            ],
        }
        extra = {"path": "favorites.js", "quote": "createFavorites({api})"}
        candidate = {**original, "evidence": [*original["evidence"], extra]}
        base = {
            "sources": {"app.js": "const state = {}\nfunction render() {}"},
            "review_checks": [{"name": "frontend"}],
            "rules": {"findings": []},
        }
        changed = {
            **base,
            "sources": {**base["sources"], extra["path"]: extra["quote"]},
        }
        report = {"model_review": {"findings": [candidate]}}
        baseline = {"model_review": {"findings": [original]}}
        rows = architecture_review.compare_findings(base, changed, report, baseline)
        self.assertEqual(rows[0]["disposition"], "unresolved")

    def test_model_delta_requires_causal_line_and_keeps_confirmed_baseline(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            original = {
                "checks": ["frontend"],
                "severity": "medium",
                "evidence": [{"path": "app.js", "quote": "const state = {}"}],
            }
            baseline = {"model_review": {"findings": [original]}}
            rows = [{"kind": "model", "disposition": "unresolved", "finding": original}]

            class Candidate:
                def git(self, *_):
                    return b"+const widget = createWidget({api});\n const state = {};"

            verdict = {
                "id": 0,
                "baseline_id": 0,
                "disposition": "new_or_extended",
                "reason": "Scope widened",
                "changed_line": " const state = {};",
            }
            with patch.object(
                architecture_review.subprocess,
                "check_output",
                return_value=json.dumps({"verdicts": [verdict]}).encode(),
            ):
                with self.assertRaisesRegex(ValueError, "changed source line"):
                    architecture_review.compare_model_deltas(
                        root, root, root, Candidate(), "base", rows, baseline
                    )
            self.assertEqual(rows[0]["disposition"], "unresolved")
            verdict.update(
                disposition="existing",
                changed_line="",
                reason="The same state owns the same lifecycle",
            )
            with patch.object(
                architecture_review.subprocess,
                "check_output",
                return_value=json.dumps({"verdicts": [verdict]}).encode(),
            ):
                architecture_review.compare_model_deltas(
                    root, root, root, Candidate(), "base", rows, baseline
                )
            self.assertEqual(rows[0]["disposition"], "existing")

    def test_architecture_review_cannot_pass_incomplete_or_changed_source(self):
        self.assertEqual(decision(0, "no_findings", True), 0)
        self.assertEqual(decision(1, "findings", True), 10)
        for args in (
            (2, "no_findings", True),
            (0, "not_run", True),
            (0, "no_findings", False),
        ):
            with self.subTest(args=args):
                self.assertEqual(decision(*args), 20)

    def test_architecture_inspection_corrects_only_one_invalid_response(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "harness-output"
            attempts = []
            problem = "findings must reference their deviating checks"

            def inspect(argv, **_):
                attempts.append(json.loads(argv[argv.index("--review-command") + 1]))
                archive = output / "architecture"
                attempt = archive / str(len(attempts))
                attempt.mkdir()
                (attempt / "model-result.json").write_text("{}")
                (archive / "latest-report.json").write_text(
                    json.dumps({"errors": [problem]})
                )
                return subprocess.CompletedProcess(argv, 2)

            with patch.object(
                architecture_review.subprocess, "run", side_effect=inspect
            ):
                code, report, _ = architecture_review.inspect_architecture(
                    root, root, output
                )
            self.assertEqual((code, report["errors"]), (2, [problem]))
            self.assertEqual(len(attempts), 2)
            self.assertEqual(
                attempts[1][-4:],
                [
                    "--correct-review",
                    str(root),
                    str(output / "architecture/1/model-result.json"),
                    problem,
                ],
            )
            self.assertTrue((output / "architecture/1/model-result.json").is_file())

    def test_review_feedback_reworks_on_findings_regardless_of_prior_rework(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory).resolve()
            review = {
                "candidate": "a" * 40,
                "base": "b" * 40,
                "source_inventory_sha256": "c" * 64,
                "source_unchanged": True,
                "tool_exit_codes": {"archcheck": 1},
                "architecture_model_status": "findings",
                "regressions": 1,
                "exit_code": 10,
            }

            def invoke(code, summary, prior_feedback=None, truncated=False):
                previous = [] if prior_feedback is None else [prior_feedback]
                previous.append(
                    {
                        "node_id": "code_review",
                        "seq": 4,
                        "status": "completed",
                        "result": {"route": "failed"},
                        "connector_receipt": {
                            "kind": "command",
                            "exit_code": code,
                            "log": {"truncated": truncated},
                            "output": json.dumps(summary),
                        },
                    }
                )
                result = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        str(Path(__file__).with_name("repository.py")),
                        "review-feedback",
                    ],
                    input=json.dumps(
                        {"workspace_path": str(workspace), "previous_results": previous}
                    ),
                    cwd=workspace,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(result.stderr, "")
                return result.returncode, json.loads(result.stdout)

            code, feedback = invoke(10, review)
            self.assertEqual(code, 0)
            self.assertEqual(feedback["candidate"], review["candidate"])
            self.assertEqual(feedback["review_seq"], 4)
            self.assertEqual(feedback["tool_exit_codes"], review["tool_exit_codes"])
            self.assertEqual(
                feedback["report_files"],
                {
                    "archcheck": "harness-output/architecture/latest-report.json",
                    "comparison": "harness-output/architecture-disposition.json",
                },
            )
            prior = {
                "node_id": "review_feedback",
                "seq": 2,
                "status": "completed",
                "result": {"route": "next"},
                "connector_receipt": {"kind": "command", "exit_code": 0},
            }
            for candidate in (review["candidate"], "d" * 40):
                with self.subTest(candidate=candidate):
                    code, feedback = invoke(
                        10, {**review, "candidate": candidate}, prior
                    )
                    self.assertEqual(code, 0)
                    self.assertEqual(feedback["reason"], "review_findings")
            for actual_code, summary, prior_feedback, truncated, reason in (
                (20, {**review, "exit_code": 20}, None, False, "review_incomplete"),
                (
                    10,
                    {**review, "source_unchanged": False},
                    None,
                    False,
                    "invalid_review_receipt",
                ),
                (10, review, None, True, "invalid_review_receipt"),
                (
                    10,
                    {**review, "tool_exit_codes": {"archcheck": 2}},
                    prior,
                    False,
                    "invalid_review_receipt",
                ),
            ):
                with self.subTest(reason=reason, truncated=truncated):
                    code, feedback = invoke(
                        actual_code, summary, prior_feedback, truncated
                    )
                    self.assertNotEqual(code, 0)
                    self.assertEqual(feedback["reason"], reason)

    def test_artifact_export_refuses_linked_parent_and_replaces_linked_destination(
        self,
    ):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            outside = root / "outside"
            outside.mkdir()
            sentinel = outside / "review.json"
            sentinel.write_text("unchanged")
            private = root / "private"
            private.mkdir()
            (private / "review.json").write_text("new report")
            workspace = root / "work"
            workspace.mkdir()
            fd = os.open(workspace, os.O_DIRECTORY)
            self.addCleanup(os.close, fd)
            output = workspace / "harness-output"
            output.symlink_to(outside)
            with self.assertRaises(OSError):
                expose_artifacts(fd, private)
            self.assertEqual(sentinel.read_text(), "unchanged")
            output.unlink()
            output.mkdir()
            (output / sentinel.name).symlink_to(sentinel)
            expose_artifacts(fd, private)
            self.assertEqual(sentinel.read_text(), "unchanged")
            self.assertEqual((output / sentinel.name).read_text(), "new report")

    def test_connector_reviews_private_checkout_and_returns_incomplete_receipt(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            work = root / "checkout"
            work.mkdir()
            git(work, "init", "-q")
            git(work, "config", "user.name", "Test")
            git(work, "config", "user.email", "test@localhost")
            source = work / "app.py"
            source.write_text("initial")
            git(work, "add", "-A")
            git(work, "commit", "-qm", "base")
            base = git(work, "rev-parse", "HEAD")
            source.write_text("candidate")
            old_state = root / "old-state"
            old_state.mkdir()
            (work / ".git/agent-platform-review").symlink_to(old_state)
            arch = root / "arch"
            arch.mkdir()
            (arch / "inspect_project.py").write_text(
                "import json,subprocess\nfrom pathlib import Path\n"
                "head = subprocess.check_output(['git','rev-parse','HEAD'],text=True).strip()\n"
                "Path('harness-output/architecture/latest-report.json').write_text(json.dumps({"
                "'git_head':head,'model_review':{'status':'not_run'},'root':str(Path.cwd()),"
                "'input':Path('app.py').read_text()}))\n"
            )
            context = dict(
                workspace_path=str(work),
                previous_results=[
                    dict(
                        node_id="prepare",
                        status="completed",
                        connector_receipt=dict(
                            exit_code=0, output=json.dumps({"head": base})
                        ),
                    )
                ],
            )
            result = subprocess.run(
                [
                    os.sys.executable,
                    str(Path(__file__).with_name("architecture_review.py").resolve()),
                    "--arch-tool-root",
                    str(arch),
                    "--arch-digest",
                    tree_digest(arch),
                ],
                cwd=work,
                input=json.dumps(context),
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 20, result.stderr)
            receipt = json.loads(result.stdout)
            report = json.loads(
                (work / "harness-output/architecture/latest-report.json").read_text()
            )
            self.assertEqual(report["git_head"], receipt["candidate"])
            self.assertEqual(receipt["tool_exit_codes"], {"archcheck": 0})
            self.assertFalse((work / "harness-output/code-review").exists())
            self.assertEqual(report["input"], "candidate")
            self.assertFalse(Path(report["root"]).is_relative_to(work))
            self.assertTrue(receipt["source_unchanged"])
            self.assertEqual(list(old_state.iterdir()), [])

            review_input = {
                "kind": "architecture-review",
                "snapshot": "fixture",
                "sources": {"policy.md": "shared policy"},
                "review_checks": [
                    {"name": "imports", "requirement": "use stable import"}
                ],
                "rules": {"findings": []},
            }
            (arch / "archcheck.py").write_text(
                "print(" + repr(json.dumps(review_input)) + ")\n"
            )
            (arch / "inspect_project.py").write_text(
                "import subprocess, json\nfrom pathlib import Path\n"
                "folder = Path('harness-output/architecture')\n"
                "attempt = folder / 'fixture'\nattempt.mkdir()\n"
                "(attempt / 'review-input.json').write_text("
                + repr(json.dumps(review_input))
                + ")\n"
                "head = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()\n"
                "(folder / 'latest-report.json').write_text(json.dumps({"
                "'git_head': head, 'snapshot': 'fixture', 'model_review': {'status': 'findings', "
                "'findings': [{'checks': ['imports'], 'severity': 'medium', "
                "'evidence': [{'path': 'policy.md', 'quote': 'shared policy'}]}]}}))\n"
                "raise SystemExit(1)\n"
            )
            args = result.args.copy()
            args[-1] = tree_digest(arch)
            comparison = subprocess.run(
                args,
                input=json.dumps(context),
                cwd=work,
                capture_output=True,
                text=True,
            )
            self.assertEqual(comparison.returncode, 0, comparison.stderr)
            self.assertEqual(
                comparison.stderr,
                "",
                "The platform merges stderr into the JSON receipt",
            )
            clean = json.loads(comparison.stdout)
            self.assertEqual(clean["baseline_findings"], 1)
            self.assertEqual(clean["regressions"], 0)
            self.assertTrue(clean["baseline_input_identical"])

            # A changed input requires a second review in a fresh baseline worktree.
            inspect = arch / "inspect_project.py"
            original_inspect = inspect.read_text()
            bundle = arch / "archcheck.py"
            original_bundle = bundle.read_text()
            load_snapshot = (
                "review_input = " + repr(review_input) + "\n"
                "import sys, os\nos.chdir(sys.argv[sys.argv.index('--root') + 1])\n"
                "review_input['sources']['app.py'] = Path('app.py').read_text()\n"
            )
            bundle.write_text(
                "import json\nfrom pathlib import Path\n"
                + load_snapshot
                + "print(json.dumps(review_input))\n"
            )
            inspect.write_text(
                original_inspect.replace(
                    "folder = Path('harness-output/architecture')\n",
                    load_snapshot + "folder = Path('harness-output/architecture')\n",
                ).replace(
                    "(attempt / 'review-input.json').write_text("
                    + repr(json.dumps(review_input))
                    + ")\n",
                    "(attempt / 'review-input.json').write_text(json.dumps(review_input))\n",
                )
            )
            changed_args = args[:-1] + [tree_digest(arch)]
            changed = subprocess.run(
                changed_args,
                input=json.dumps(context),
                cwd=work,
                capture_output=True,
                text=True,
            )
            checked = json.loads(changed.stdout)
            self.assertEqual(changed.returncode, 0, checked)
            self.assertFalse(checked["baseline_input_identical"])
            self.assertEqual(checked["baseline_findings"], 1)
            self.assertTrue(
                (work / "harness-output/architecture-baseline.json").is_file()
            )
            # Keep failed baseline evidence available for diagnosis without
            # classifying the candidate or handing it to QA.
            inspect.write_text(
                inspect.read_text().replace(
                    "raise SystemExit(1)\n",
                    "if Path('app.py').read_text() == 'initial':\n"
                    "    path = folder / 'latest-report.json'\n"
                    "    report = json.loads(path.read_text())\n"
                    "    report['model_review'] = {'status': 'incomplete'}\n"
                    "    path.write_text(json.dumps(report))\n"
                    "    raise SystemExit(2)\n"
                    "raise SystemExit(1)\n",
                )
            )
            command = args[:-1] + [tree_digest(arch)]
            failed = subprocess.run(
                command,
                input=json.dumps(context),
                cwd=work,
                capture_output=True,
                text=True,
            )
            receipt = json.loads(failed.stdout)
            self.assertEqual(failed.returncode, 20, receipt)
            retained = json.loads(
                (work / "harness-output/architecture-baseline.json").read_text()
            )
            self.assertEqual(retained["git_head"], base)
            self.assertEqual(retained["model_review"]["status"], "incomplete")
            self.assertIn("status=incomplete", receipt["errors"][0])
            inspect.write_text(original_inspect)
            bundle.write_text(original_bundle)

            # With the same exact review input, invalid references can prevent
            # cataloguing old model findings without introducing a candidate delta.
            fake = arch / "inspect_project.py"
            broken = (
                fake.read_text()
                .replace(
                    "'git_head': head, 'snapshot': 'fixture', 'model_review': {'status': 'findings',",
                    "'git_head': head, 'snapshot': 'fixture', 'model_review': {'status': 'incomplete',",
                )
                .replace(
                    "raise SystemExit(1)",
                    (
                        "path = folder / 'latest-report.json'\n"
                        "report = json.loads(path.read_text())\n"
                        "report['errors'] = ['evidence quotation must match one exact unique span: policy.md']\n"
                        "report['model_review']['findings'] = []\n"
                        "path.write_text(json.dumps(report))\n"
                        "raise SystemExit(2)"
                    ),
                )
            )
            fake.write_text(broken)

            def run_review():
                command = args[:-1] + [tree_digest(arch)]
                completed = subprocess.run(
                    command,
                    input=json.dumps(context),
                    cwd=work,
                    capture_output=True,
                    text=True,
                )
                return completed.returncode, json.loads(completed.stdout)

            code, checked = run_review()
            self.assertEqual(code, 0)
            self.assertTrue(checked["baseline_input_identical"])
            self.assertTrue(checked["baseline_model_incomplete"])
            self.assertEqual(checked["regressions"], 0)
            (arch / "archcheck.py").write_text(
                "print("
                + repr(
                    json.dumps({**review_input, "sources": {"policy.md": "changed"}})
                )
                + ")\n"
            )
            code, checked = run_review()
            self.assertEqual(code, 20)
            self.assertEqual(checked["architecture_model_status"], "incomplete")

    def test_publish_entry_pushes_exact_reviewed_files_with_ignored_output(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            work = root / "checkout"
            remote = root / "remote.git"
            work.mkdir()
            git(root, "init", "--bare", str(remote))
            git(work, "init", "-q")
            git(work, "config", "user.name", "Test")
            git(work, "config", "user.email", "test@localhost")
            run = {
                "run_id": "a" * 32,
                "workspace_path": str(work.resolve()),
                "previous_results": [],
            }
            branch = "workflow/" + run["run_id"]
            git(work, "switch", "-c", branch)
            origin = "https://github.com/owner/example.git"
            git(work, "remote", "add", "origin", origin)
            git(work, "config", "remote.origin.pushurl", str(remote))
            (work / ".gitignore").write_text("harness-output/\n")
            (work / "remove").write_text("original")
            git(work, "add", "-A")
            git(work, "commit", "-qm", "base")
            (work / "remove").unlink()
            special = ":(glob)*\nexample.py"
            (work / special).write_text("pass")
            (work / "harness-output").mkdir()
            (work / "harness-output/excluded").write_text("private output")
            candidate = load_candidate_runtime().candidate_commit(work)
            run["previous_results"].append(
                dict(
                    node_id="code_review",
                    status="completed",
                    connector_receipt={
                        "exit_code": 0,
                        "output": json.dumps(
                            dict(
                                candidate=candidate, exit_code=0, source_unchanged=True
                            )
                        ),
                    },
                )
            )
            directory = task_docs(run)
            (work / directory).mkdir(parents=True)
            for node in ("qa", "report"):
                name = directory + "/" + ("pr.md" if node == "report" else node + ".md")
                (work / name).write_text("Reviewed evidence")
                run["previous_results"].append(
                    dict(
                        node_id=node,
                        status="completed",
                        result=dict(route="next", artifacts=[name]),
                    )
                )
            log = directory + "/smoke.log"
            contents = b"scope=quick\r\nresult=passed\r\n"
            (work / log).write_bytes(contents)
            run["previous_results"][-2]["result"]["artifacts"].append(log)
            repository = str(Path(__file__).with_name("repository.py").resolve())
            precheck = [os.sys.executable, repository, "check-reviewed"]
            (work / "unexpected.py").write_text("pass")
            rejected = subprocess.run(
                precheck,
                cwd=work,
                input=json.dumps(run),
                text=True,
                capture_output=True,
            )
            self.assertEqual(rejected.returncode, 10, rejected.stderr)
            self.assertIn("unexpected.py", rejected.stdout)
            (work / "unexpected.py").unlink()
            subprocess.run(
                precheck, cwd=work, input=json.dumps(run), text=True, check=True
            )
            receipt = json.loads(
                subprocess.check_output(
                    [
                        os.sys.executable,
                        repository,
                        "publish",
                        "--repository",
                        "owner/example",
                        "--reviewed-source",
                        "--task-docs",
                    ],
                    cwd=work,
                    input=json.dumps(run),
                    text=True,
                )
            )
            self.assertEqual(receipt["head"], git(remote, "rev-parse", branch))
            names = subprocess.check_output(
                ["git", "-C", str(remote), "ls-tree", "-rz", "--name-only", branch]
            ).split(b"\0")
            self.assertIn(os.fsencode(special), names)
            self.assertNotIn(b"remove", names)
            self.assertNotIn(b"harness-output/excluded", names)
            self.assertIn(os.fsencode(directory + "/qa.md"), names)
            self.assertIn(os.fsencode(directory + "/pr.md"), names)
            self.assertEqual(
                subprocess.check_output(
                    ["git", "-C", str(remote), "show", branch + ":" + log]
                ),
                contents,
            )

    def test_role_flow_requires_tests_reviews_qa_and_delivery_gate(self):
        graph = json.loads(
            Path(__file__).with_name("software-delivery.json").read_text()
        )
        modified = configure(graph)
        self.assertIn("intake", [n["id"] for n in graph["nodes"]])
        self.assertEqual(
            [n["id"] for n in modified["nodes"]],
            [
                "prepare",
                "issue",
                "requirements",
                "design",
                "development",
                "tests",
                "code_review",
                "qa",
                "qa_check",
                "approval",
                "report",
                "publish_check",
                "publish",
                "pr",
                "done",
            ],
        )
        self.assertEqual(
            {
                (e["source"], e["target"])
                for e in modified["edges"]
                if e["route"] != "next"
            },
            {
                ("design", "requirements"),
                ("development", "design"),
                ("tests", "development"),
                ("code_review", "development"),
                ("qa", "development"),
                ("qa_check", "qa"),
                ("report", "qa"),
            },
        )
        self.assertIn(
            ("code_review", "next", "qa"),
            {(e["source"], e["route"], e["target"]) for e in modified["edges"]},
        )
        for blocked in (
            "requirements",
            "design",
            "development",
            "tests",
            "code_review",
            "qa",
            "qa_check",
            "approval",
            "publish_check",
        ):
            seen = set()
            pending = [modified["entry"]]
            while pending:
                n = pending.pop()
                if n in seen or n == blocked:
                    continue
                seen.add(n)
                pending.extend(
                    e["target"] for e in modified["edges"] if e["source"] == n
                )
            self.assertNotIn("done", seen, blocked)
        skills = role_skills(Path("/roles"), Path("/qa"))
        self.assertEqual(skills["development"], [])
        self.assertEqual(skills["report"], [])
        self.assertEqual(
            skills["requirements"],
            [
                Path("/roles/defining-platform-products-cn"),
                Path("/roles/batch-grill-me"),
            ],
        )

    def test_visual_pr_uses_screenshots_from_reviewed_development_candidate(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            git(root, "init", "-q")
            git(root, "remote", "add", "origin", "https://github.com/owner/project.git")
            (root / "app.py").write_text("pass\n")
            git(root, "add", "--all")
            without_screenshots = git(root, "write-tree")
            run = {"run_id": "a" * 32}
            directory = task_docs(run)
            before, after = [
                directory + f"/development/evidence/{name}.png"
                for name in ("before", "after")
            ]
            pr = root / directory / "pr.md"
            (root / before).parent.mkdir(parents=True)
            for name in (before, after):
                (root / name).write_bytes(b"\x89PNG\r\n\x1a\n")
            git(root, "add", "--all")
            url = f"https://raw.githubusercontent.com/owner/project/workflow/{run['run_id']}/"
            params = {
                "visual_evidence": "before_after",
                "before": [before],
                "after": [after],
            }
            report = directory + "/qa.md"
            (root / report).write_text("Independent QA evidence")
            qa = {"route": "next", "artifacts": [report]}

            def review(tree):
                return {
                    "node_id": "code_review",
                    "status": "completed",
                    "connector_receipt": {
                        "exit_code": 0,
                        "output": json.dumps(
                            {
                                "candidate": tree,
                                "exit_code": 0,
                                "source_unchanged": True,
                            }
                        ),
                    },
                }

            run["previous_results"] = [
                {
                    "node_id": "development",
                    "status": "completed",
                    "result": {
                        "route": "next",
                        "artifacts": [before, after],
                        "params": params,
                    },
                },
                review(git(root, "write-tree")),
                {"node_id": "qa", "status": "completed", "result": qa},
            ]

            def verify():
                git(root, "add", "--all")
                verify_reviewed_tree(root, run, git(root, "write-tree"))

            pr.write_text(f"![Before]({url}{before})\n[After]({url}{after})\n")
            with self.assertRaisesRegex(ValueError, "Embed each delivered screenshot"):
                verify()
            pr.write_text(f"![Before]({url}{before})\n![After]({url}{after})\n")
            verify()
            run["previous_results"][1] = review(without_screenshots)
            qa["artifacts"] = [report, before, after]
            with self.assertRaisesRegex(
                ValueError, "Screenshot missing from the reviewed candidate"
            ):
                verify()

    def test_reviewed_tree_accepts_evidence_but_rejects_source_changes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            git(root, "init", "-q")
            source = root / "app.py"
            source.write_text("pass\n")
            git(root, "add", "--all")
            candidate = git(root, "write-tree")
            run = {"run_id": "a" * 32, "previous_results": []}
            directory = task_docs(run)
            evidence = directory + "/evidence.log"
            pr = directory + "/pr.md"
            review = {
                "node_id": "code_review",
                "status": "completed",
                "connector_receipt": {
                    "exit_code": 0,
                    "output": json.dumps(
                        {
                            "candidate": candidate,
                            "exit_code": 0,
                            "source_unchanged": True,
                        }
                    ),
                },
            }
            run["previous_results"].append(review)
            (root / directory).mkdir(parents=True)
            for name in (evidence, pr):
                (root / name).write_text("Evidence")
            qa = {
                "node_id": "qa",
                "status": "completed",
                "result": {"route": "next", "artifacts": [evidence]},
            }
            run["previous_results"].append(qa)
            git(root, "add", "--all")
            verify_reviewed_tree(root, run, git(root, "write-tree"))

            # A report can ask QA to supplement the evidence without a source
            # change or a fresh code review. Both declared additions still belong.
            supplement = directory + "/evidence-supplement.html"
            (root / supplement).write_text("Supplemented evidence")
            run["previous_results"].extend(
                [
                    {
                        "node_id": "report",
                        "status": "completed",
                        "result": {"route": "qa"},
                    },
                    {**qa, "result": {"route": "next", "artifacts": [supplement]}},
                ]
            )
            git(root, "add", "--all")
            verify_reviewed_tree(root, run, git(root, "write-tree"))

            # A source fix needs a new approval from QA after the new review.
            specification = directory + "/requirements.md"
            (root / specification).write_text("Approved requirements")
            source.write_text("print('fixed')\n")
            git(root, "add", "--all")
            next_candidate = git(root, "write-tree")
            run["previous_results"].append(
                {
                    **review,
                    "connector_receipt": {
                        "exit_code": 0,
                        "output": json.dumps(
                            {
                                "candidate": next_candidate,
                                "exit_code": 0,
                                "source_unchanged": True,
                            }
                        ),
                    },
                }
            )
            with self.assertRaisesRegex(ValueError, "QA handoff"):
                verify_reviewed_tree(root, run, next_candidate)

            artifact = directory + "/evidence-2.html"
            (root / artifact).write_text("Second round evidence")
            verdict = {"route": "development", "artifacts": [artifact]}
            run["previous_results"].append({**qa, "result": verdict})
            git(root, "add", "--all")
            tree = git(root, "write-tree")
            with self.assertRaisesRegex(ValueError, "QA handoff"):
                verify_reviewed_tree(root, run, tree)
            verdict["route"] = "next"
            verdict["artifacts"] = [evidence]
            with self.assertRaisesRegex(ValueError, "no new evidence"):
                verify_reviewed_tree(root, run, next_candidate)
            verdict["artifacts"] = [artifact]
            verify_reviewed_tree(root, run, tree)
            verdict["artifacts"].append(specification)
            (root / specification).write_text("Modified after code review")
            git(root, "add", "--all")
            with self.assertRaisesRegex(ReviewedSourceChanged, "requirements.md"):
                verify_reviewed_tree(root, run, git(root, "write-tree"))
            (root / specification).write_text("Approved requirements")
            source.chmod(0o755)
            git(root, "add", "--all")
            with self.assertRaisesRegex(ReviewedSourceChanged, "app.py"):
                verify_reviewed_tree(root, run, git(root, "write-tree"))
            source.chmod(0o644)
            (root / directory / "unlisted.log").write_text("{}")
            git(root, "add", "--all")
            with self.assertRaisesRegex(ReviewedSourceChanged, "unlisted.log"):
                verify_reviewed_tree(root, run, git(root, "write-tree"))

    def test_qa_checks_the_same_artifacts_before_approval_and_publication(self):
        graph = json.loads(
            Path(__file__).with_name("software-delivery.json").read_text()
        )
        routes = {
            (edge["source"], edge["route"]): edge["target"]
            for edge in configure(graph)["edges"]
        }
        self.assertEqual(routes["qa", "next"], "qa_check")
        self.assertEqual(routes["qa_check", "next"], "approval")
        self.assertEqual(routes["qa_check", "failed"], "qa")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            git(root, "init")
            run = {"run_id": "a" * 32, "previous_results": []}
            directory = task_docs(run)
            old_log = directory + "/qa/first.log"
            new_log = directory + "/qa/exec-22/first.log"
            old_fixture = directory + "/qa/fixture_test.go"
            (root / new_log).parent.mkdir(parents=True)
            (root / old_log).write_text("retained first run\n")
            git(root, "add", "--all")
            candidate = git(root, "write-tree")
            run["previous_results"] = [
                {
                    "node_id": "code_review",
                    "status": "completed",
                    "connector_receipt": {
                        "exit_code": 0,
                        "output": json.dumps(
                            {
                                "candidate": candidate,
                                "exit_code": 0,
                                "source_unchanged": True,
                            }
                        ),
                    },
                },
                {
                    "node_id": "qa",
                    "status": "completed",
                    "result": {
                        "route": "next",
                        "artifacts": [new_log, old_fixture],
                    },
                },
            ]
            (root / new_log).write_text("second run\n")
            (root / directory / "pr.md").write_text("PR body\n")
            git(root, "add", "--all")
            with self.assertRaisesRegex(ValueError, "fixture_test.go"):
                verify_reviewed_tree(root, run, git(root, "write-tree"))

            run["previous_results"][-1]["result"]["artifacts"] = [new_log]
            (root / directory / "pr.md").unlink()
            (root / old_log).write_text("overwritten\n")
            git(root, "add", "--all")
            with self.assertRaisesRegex(ReviewedSourceChanged, "qa/first.log"):
                verify_reviewed_tree(root, run, git(root, "write-tree"), pr_ready=False)
            (root / old_log).write_text("retained first run\n")
            git(root, "add", "--all")
            verify_reviewed_tree(root, run, git(root, "write-tree"), pr_ready=False)
            with self.assertRaisesRegex(ValueError, "pr.md"):
                verify_reviewed_tree(root, run, git(root, "write-tree"))
            (root / directory / "pr.md").write_text("PR body\n")
            git(root, "add", "--all")
            verify_reviewed_tree(root, run, git(root, "write-tree"))

    def test_install_retains_asset_versions_and_detects_local_drift(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "skill"
            source.mkdir()
            (source / "SKILL.md").write_text("first")
            old, previous = snapshot(source, root / "installed", False)
            (source / "SKILL.md").write_text("second")
            with self.assertRaisesRegex(ValueError, "--upgrade"):
                snapshot(source, root / "installed", False, previous)
            new, _ = snapshot(source, root / "installed", True, previous)
            self.assertEqual((old / "SKILL.md").read_text(), "first")
            self.assertEqual((new / "SKILL.md").read_text(), "second")
            (new / "SKILL.md").write_text("drift")
            with self.assertRaisesRegex(ValueError, "recorded digest"):
                snapshot(source, root / "installed", True, previous)

    def test_parser_runtime_upgrade_preserves_frozen_copy_and_checks_drift(self):
        versions = dict.fromkeys(PARSERS, "1.0.0")
        packages = {
            "node_modules/" + name: {"version": v} for name, v in versions.items()
        }

        def locked_install(argv, *, cwd, **kwargs):
            self.assertEqual(argv[:2], ["npm", "ci"])
            modules = cwd / "node_modules"
            modules.mkdir()
            (modules / "parser").write_text("locked dependency")

        with (
            tempfile.TemporaryDirectory() as temporary,
            patch(
                "asset_snapshot.parser_runtime", return_value={"node": "a", "npm": "x"}
            ) as runtime,
            patch(
                "asset_snapshot.subprocess.run", side_effect=locked_install
            ) as installs,
            patch(
                "asset_snapshot.subprocess.check_output",
                return_value=json.dumps(versions),
            ),
        ):
            root = Path(temporary)
            source = root / "tool"
            source.mkdir()
            (source / "package.json").write_text(json.dumps({"dependencies": versions}))
            (source / "package-lock.json").write_text(
                json.dumps({"packages": packages})
            )
            assets = root / "assets"
            # Exercise an installation made before runtime-specific copies existed.
            old, previous = snapshot(source, assets, False)
            previous["parser_installation"] = prepare_arch_parsers(old)
            old_receipt = old.with_name("tool-parsers.json").read_bytes()
            self.assertEqual(
                snapshot_arch(source, assets, False, previous), (old, previous)
            )
            runtime.return_value = {"node": "b", "npm": "x"}
            with self.assertRaisesRegex(ValueError, "--upgrade"):
                snapshot_arch(source, assets, False, previous)
            dependency = old / "node_modules/parser"
            dependency.write_text("tamper")
            with self.assertRaisesRegex(ValueError, "parser files"):
                snapshot_arch(source, assets, True, previous)
            dependency.write_text("locked dependency")
            new, current = snapshot_arch(source, assets, True, previous)
            self.assertNotEqual(old, new)
            self.assertEqual(previous["sha256"], current["sha256"])
            self.assertEqual(
                current["parser_installation"]["runtime"], runtime.return_value
            )
            self.assertEqual(
                snapshot_arch(source, assets, False, current), (new, current)
            )
            self.assertEqual(snapshot_arch(source, assets, False), (new, current))
            self.assertEqual(
                old.with_name("tool-parsers.json").read_bytes(), old_receipt
            )
            self.assertEqual(installs.call_count, 2)
            (new / "node_modules/parser").write_text("tamper")
            with self.assertRaisesRegex(ValueError, "parser files"):
                snapshot_arch(source, assets, True, current)

    def test_source_snapshot_ignores_generated_dependencies_and_private_environment(
        self,
    ):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "tool"
            source.mkdir()
            (source / "package-lock.json").write_text("{}")
            (source / ".env.local").write_text("private fixture")
            dependencies = source / "node_modules"
            (dependencies / ".bin").mkdir(parents=True)
            (dependencies / "parser").write_text("generated fixture")
            link = dependencies / ".bin" / "parser"
            link.symlink_to("../parser")
            installed, receipt = snapshot(source, root / "installed", False)
            self.assertTrue(link.is_symlink())
            self.assertFalse((installed / "node_modules").exists())
            self.assertFalse((installed / ".env.local").exists())
            (dependencies / "parser").write_text("updated generated fixture")
            self.assertEqual(tree_digest(source), receipt["sha256"])
            self.assertEqual(
                snapshot(source, root / "installed", False, receipt)[0], installed
            )

    def test_review_checks_out_pinned_main_separately_from_pending_merge_candidate(
        self,
    ):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            workspace, private, tool = root / "task", root / "private", root / "tool"
            for path in (workspace, private, tool):
                path.mkdir()
            runtime = load_candidate_runtime()
            runtime.git(workspace, "init", "--quiet", "--initial-branch=main")
            runtime.git(workspace, "config", "user.name", "Fixture")
            runtime.git(workspace, "config", "user.email", "fixture@example.invalid")

            def commit_file(name, value):
                (workspace / name).write_text(value)
                runtime.git(workspace, "add", "--", name)
                runtime.git(workspace, "commit", "--quiet", "-m", name)

            commit_file("original.txt", "old main")
            runtime.git(workspace, "branch", "feature")
            commit_file("new-main.txt", "new main")
            base = runtime.git(workspace, "rev-parse", "HEAD").decode().strip()
            runtime.git(workspace, "checkout", "--quiet", "feature")
            commit_file("feature.txt", "verified feature")
            runtime.git(workspace, "merge", "--quiet", "--no-commit", "main")
            branch = runtime.git(workspace, "rev-parse", "HEAD").decode().strip()
            self.assertNotEqual(base, branch)
            context = {
                "workspace_path": str(workspace),
                "previous_results": [
                    {
                        "node_id": "prepare",
                        "status": "completed",
                        "connector_receipt": {
                            "exit_code": 0,
                            "output": json.dumps(
                                {"head": branch, "integration_base": base}
                            ),
                        },
                    }
                ],
            }

            def read_baseline(
                _args,
                git_runtime,
                _arch,
                _output,
                _workspace,
                pinned_base,
                _before,
                _candidate,
                **_options,
            ):
                checkout = Path.cwd()
                baseline = private / "baseline"
                git_runtime.git(
                    checkout,
                    "worktree",
                    "add",
                    "--quiet",
                    "--detach",
                    str(baseline),
                    pinned_base,
                )
                self.assertEqual((baseline / "new-main.txt").read_text(), "new main")
                self.assertFalse((baseline / "feature.txt").exists())
                self.assertEqual(
                    (checkout / "feature.txt").read_text(), "verified feature"
                )
                return "reviewed both trees"

            with (
                patch("asset_snapshot.tree_digest", return_value="fixture"),
                patch("asset_snapshot.verify_arch_parsers"),
                patch("sys.stdin", io.StringIO(json.dumps(context))),
                patch("architecture_review.run_archcheck", side_effect=read_baseline),
            ):
                args = SimpleNamespace(arch_tool_root=tool, arch_digest="fixture")
                self.assertEqual(
                    architecture_review.review(args, runtime, workspace, private),
                    "reviewed both trees",
                )
            self.assertEqual(
                runtime.git(workspace, "rev-parse", "HEAD").decode().strip(), branch
            )
            self.assertEqual(
                runtime.git(workspace, "rev-parse", "MERGE_HEAD").decode().strip(), base
            )

    def test_review_uses_completed_platform_receipt_not_agent_result(self):
        row = {
            "node_id": "prepare",
            "status": "completed",
            "result": {"head": "b" * 40},
            "connector_receipt": {
                "exit_code": 0,
                "output": json.dumps({"head": "a" * 40}),
            },
        }
        self.assertEqual(prepared_head({"previous_results": [row]}), "a" * 40)
        row["connector_receipt"]["log"] = {"truncated": True}
        with self.assertRaises(ValueError):
            prepared_head({"previous_results": [row]})
