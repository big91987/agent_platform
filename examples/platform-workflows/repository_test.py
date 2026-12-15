"""Real local Git repositories exercise publish boundaries; no remote API mock."""

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location(
    "repository", Path(__file__).with_name("repository.py")
)
repo = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(repo)


class RepositoryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.remote = self.root / "remote.git"
        subprocess.run(
            ["git", "init", "--bare", str(self.remote)], check=True, capture_output=True
        )
        self.workspace = self.root / "workspace"
        subprocess.run(
            ["git", "clone", str(self.remote), str(self.workspace)],
            check=True,
            capture_output=True,
        )
        for key, value in [
            ("user.name", "Workflow Test"),
            ("user.email", "workflow@example.invalid"),
        ]:
            repo.git(self.workspace, "config", key, value)
        repo.git(self.workspace, "checkout", "-b", "main")
        (self.workspace / "README.md").write_text("Example\n")
        repo.git(self.workspace, "add", "README.md")
        repo.git(self.workspace, "commit", "-m", "initial")
        repo.git(self.workspace, "push", "origin", "main")
        self.run = {
            "run_id": "a" * 32,
            "input": "Add a feature",
            "workspace_path": str(self.workspace),
        }

    def test_delivery_tests_reject_oversized_output_before_running(self):
        output = self.workspace / "temporary-build"
        with output.open("wb") as file:
            file.truncate(5 * 1024 * 1024 + 1)
        output.chmod(0o755)
        marker = self.root / "test-ran"
        command = [
            sys.executable,
            "-c",
            f"from pathlib import Path; Path({str(marker)!r}).touch()",
        ]
        with self.assertRaisesRegex(ValueError, "publication limit: temporary-build"):
            repo.run_tests(self.workspace, self.run, command, reviewed_source=True)
        self.assertFalse(marker.exists())

        ignored = self.workspace / "test-results"
        ignored.mkdir()
        (self.workspace / ".gitignore").write_text("/test-results/\n")
        output.rename(ignored / output.name)
        self.assertEqual(
            repo.run_tests(self.workspace, self.run, command, reviewed_source=True), 0
        )
        self.assertTrue(marker.is_file())

    def qa_handoff(self, names):
        self.run["previous_results"] = [
            {
                "node_id": "code_review",
                "status": "completed",
                "connector_receipt": {
                    "exit_code": 0,
                    "output": json.dumps(
                        {
                            "candidate": repo.git(self.workspace, "rev-parse", "HEAD"),
                            "exit_code": 0,
                            "source_unchanged": True,
                        }
                    ),
                },
            },
            {
                "node_id": "qa",
                "status": "completed",
                "result": {"route": "next", "artifacts": names},
            },
        ]

    def check_qa(self, operation="check-qa"):
        return subprocess.run(
            [sys.executable, repo.__file__, operation],
            cwd=self.workspace,
            input=json.dumps(self.run),
            text=True,
            capture_output=True,
        )

    def test_qa_packages_a_new_script_copy_as_data_and_rechecks_it(self):
        name = repo.task_docs(self.run) + "/qa/round-8/proof.sh.txt"
        f = self.workspace / name
        f.parent.mkdir(parents=True)
        data = b"#!/bin/sh\necho sample\n"
        f.write_bytes(data)
        f.chmod(0o750)
        self.qa_handoff([name])
        # The release guard cannot repair or publish an executable.
        held = self.check_qa("check-reviewed")
        self.assertEqual(held.returncode, 10, held.stderr)
        self.assertIn("100755", held.stdout)
        self.assertTrue(f.stat().st_mode & 0o111)
        first = self.check_qa()
        self.assertEqual(first.returncode, 0, first.stderr + first.stdout)
        self.assertIn(name, first.stdout)
        self.assertEqual(f.read_bytes(), data)
        self.assertEqual(f.stat().st_mode & 0o777, 0o640)
        self.assertEqual(
            repo.git(self.workspace, "diff", "--cached", "--name-only"), ""
        )
        second = self.check_qa()
        self.assertEqual(second.returncode, 0)
        self.assertNotIn(name, second.stdout)
        (f.parents[2] / "pr.md").write_text("Report\n")
        self.assertEqual(self.check_qa("check-reviewed").returncode, 0)

    def test_qa_rejects_unlisted_links_and_previously_reviewed_modes(self):
        base = repo.task_docs(self.run) + "/qa/"
        root = self.workspace / base
        root.mkdir(parents=True)
        proof = root / "proof.sh.txt"
        original = self.root / "outside"
        original.write_text("private fixture\n")
        original.chmod(0o755)
        self.qa_handoff([base + proof.name])
        for link in (proof.symlink_to, proof.hardlink_to):
            link(original)
            result = self.check_qa()
            self.assertEqual(result.returncode, 10, result.stderr)
            self.assertIn(proof.name, result.stdout)
            self.assertTrue(original.stat().st_mode & 0o111)
            proof.unlink()
        proof.write_text("reviewed evidence")
        repo.git(self.workspace, "add", "--all")
        repo.git(self.workspace, "commit", "-m", "prior evidence")
        self.qa_handoff([base + proof.name])
        proof.chmod(0o755)
        self.assertEqual(self.check_qa().returncode, 10)
        self.assertTrue(proof.stat().st_mode & 0o111)
        proof.chmod(0o644)
        f = root / "raw.sh"
        f.write_text("example")
        f.chmod(0o755)
        self.qa_handoff([base + f.name])
        rejected = self.check_qa()
        self.assertEqual(rejected.returncode, 10)
        self.assertIn(".txt", rejected.stdout)
        self.assertTrue(f.stat().st_mode & 0o111)

    def test_qa_never_repairs_other_changes_or_old_handoffs(self):
        name = repo.task_docs(self.run) + "/qa/current/run.log"
        proof = self.workspace / name
        proof.parent.mkdir(parents=True)
        proof.write_bytes(b"checked")
        proof.chmod(0o755)
        self.qa_handoff([name])
        readme = self.workspace / "README.md"
        original = readme.read_bytes()
        readme.write_bytes(b"product edited")
        self.assertEqual(self.check_qa().returncode, 10)
        self.assertTrue(proof.stat().st_mode & 0o111)
        readme.write_bytes(original)
        steps = self.run["previous_results"]
        steps.append(steps[-1])
        self.assertEqual(self.check_qa().returncode, 10)
        self.assertTrue(proof.stat().st_mode & 0o111)
        steps.pop()
        self.qa_handoff([name + ".missing.txt"])
        self.assertEqual(self.check_qa().returncode, 10)
        self.assertTrue(proof.stat().st_mode & 0o111)
        self.qa_handoff([name])
        self.assertEqual(self.check_qa().returncode, 0)
        self.assertEqual(proof.read_bytes(), b"checked")
        self.assertFalse(proof.stat().st_mode & 0o111)

    def test_fixed_tests_reuse_only_same_input_after_a_complete_pass(self):
        record = self.root / "checks"
        command = [
            sys.executable,
            "-c",
            (
                "from pathlib import Path; path = Path("
                + repr(str(record))
                + "); path.write_text((path.read_text() if path.exists() else '') + 'x')"
            ),
        ]
        docs = self.workspace / repo.task_docs(self.run)
        docs.mkdir(parents=True)
        note = docs / "implementation.md"
        note.write_text("Initial report")
        self.run["previous_results"] = []

        def verify():
            stream = io.StringIO()
            with contextlib.redirect_stdout(stream):
                code = repo.run_tests(
                    self.workspace, self.run, command, reuse_pass=True
                )
            self.assertEqual(code, 0)
            return stream.getvalue()

        self.assertIn("reuse_pass", repo.run_tests.__kwdefaults__ or {})
        output = verify()
        self.run["previous_results"] = [
            {
                "seq": 3,
                "node_id": "tests",
                "status": "completed",
                "result": {"route": "next"},
                "connector_receipt": {
                    "kind": "command",
                    "exit_code": 0,
                    "log": {"truncated": False},
                    "output": output,
                },
            }
        ]
        note.write_text("Updated report")
        self.assertEqual(json.loads(verify().splitlines()[0])["original_seq"], 3)
        self.assertEqual(record.read_text(), "x")
        (docs / "development").mkdir()
        for path in (
            "development.md",
            "development-note.md",
            "development/implementation.md",
        ):
            with self.subTest(note=path):
                updated_note = docs / path
                note.rename(updated_note)
                note = updated_note
                receipt = json.loads(verify().splitlines()[0])
                self.assertEqual(receipt.get("original_seq"), 3)
                self.assertEqual(record.read_text(), "x")
        review_evidence = docs / "development" / "review-evidence-round.md"
        review_evidence.write_text("Compared candidate and baseline")
        self.assertEqual(json.loads(verify().splitlines()[0])["original_seq"], 3)
        self.assertEqual(record.read_text(), "x")
        (self.workspace / "README.md").write_text("Different input")
        verify()
        self.assertEqual(record.read_text(), "xx")
        (self.workspace / "README.md").write_text("Example\n")
        self.run["previous_results"][0]["connector_receipt"]["log"]["truncated"] = True
        verify()
        self.assertEqual(record.read_text(), "xxx")

    def test_fixed_test_reuse_verifies_original_and_latest_result(self):
        marker = self.root / "command"
        command = [
            sys.executable,
            "-c",
            f"from pathlib import Path; Path({str(marker)!r}).touch()",
        ]

        def verify(*previous):
            self.run["previous_results"] = list(previous)
            marker.unlink(missing_ok=True)
            with contextlib.redirect_stdout(io.StringIO()) as stream:
                self.assertEqual(
                    repo.run_tests(self.workspace, self.run, command, reuse_pass=True),
                    0,
                )
            output = stream.getvalue()
            header = json.loads(output.splitlines()[0])
            self.assertEqual(marker.exists(), header["mode"] == "executed")
            return {
                "seq": len(previous) + 1,
                "node_id": "tests",
                "status": "completed",
                "result": {"route": "next"},
                "connector_receipt": {
                    "kind": "command",
                    "exit_code": 0,
                    "log": {"truncated": False},
                    "output": output,
                },
            }

        first = verify()
        lines = first["connector_receipt"]["output"].splitlines()
        header, finish = json.loads(lines[0]), json.loads(lines[-1])
        for field in ("preflight_ms", "fingerprint_ms"):
            self.assertGreaterEqual(header[field], 0)
        for field in ("command_ms", "recheck_ms"):
            self.assertGreaterEqual(finish["fixed_test_timing"][field], 0)
        reused = verify(first)
        reused_output = json.loads(reused["connector_receipt"]["output"])
        self.assertIn("fingerprint_ms", reused_output)
        self.assertNotIn("command_ms", reused_output)
        self.assertFalse(marker.exists())
        again = verify(first, reused)
        self.assertFalse(marker.exists())
        self.assertEqual(
            json.loads(again["connector_receipt"]["output"])["original_seq"], 1
        )
        # A reuse pointer is not evidence when the actual command receipt is unavailable.
        verify(reused)
        self.assertTrue(marker.exists())
        verify(dict(first, status="failed"), reused)
        self.assertTrue(marker.exists())
        verify(first, dict(reused, result={"route": "failed"}))
        self.assertTrue(marker.exists())
        for partial in (
            {"exit_code": False},
            {"log": "missing"},
            {"log": {"truncated": True}},
        ):
            verify(
                dict(
                    first, connector_receipt={**first["connector_receipt"], **partial}
                ),
                reused,
            )
            self.assertTrue(marker.exists())
        for bad in ("[]", "null", "{}"):
            broken = dict(reused["connector_receipt"], output=bad)
            verify(first, dict(reused, connector_receipt=broken))
            self.assertTrue(marker.exists())

    def test_failed_fixed_command_reports_execution_without_a_success_recheck(self):
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            code = repo.run_tests(
                self.workspace,
                self.run,
                [sys.executable, "-c", "raise SystemExit(7)"],
                reuse_pass=True,
            )
        self.assertEqual(code, 7)
        timing = json.loads(stream.getvalue().splitlines()[-1])["fixed_test_timing"]
        self.assertGreaterEqual(timing["command_ms"], 0)
        self.assertNotIn("recheck_ms", timing)

    def test_fixed_tests_still_recheck_inputs_after_the_command(self):
        command = [
            sys.executable,
            "-c",
            'from pathlib import Path; Path("README.md").write_text("mutated")',
        ]
        with (
            contextlib.redirect_stdout(io.StringIO()),
            self.assertRaisesRegex(ValueError, "inputs changed"),
        ):
            repo.run_tests(self.workspace, self.run, command, reuse_pass=True)

    def test_visual_handoff_is_checked_before_running_fixed_tests(self):
        self.run["previous_results"] = [
            {
                "node_id": "development",
                "status": "completed",
                "result": {
                    "route": "next",
                    "params": {
                        "visual_evidence": "before_after",
                        "before": ["before.png"],
                        "after": ["paired.png", "supplement.png"],
                    },
                },
            }
        ]
        marker = self.root / "fixed-test"
        command = [
            sys.executable,
            "-c",
            f"from pathlib import Path; Path({str(marker)!r}).touch()",
        ]
        with self.assertRaisesRegex(ValueError, "paired before and after screenshots"):
            repo.run_tests(self.workspace, self.run, command, reviewed_source=True)
        self.assertFalse(marker.exists())

    def test_fixed_test_reuse_after_only_reviewed_release_attachments(self):
        marker = self.root / "fixed-test"
        command = [
            sys.executable,
            "-c",
            f"from pathlib import Path; Path({str(marker)!r}).touch()",
        ]

        def verify():
            with contextlib.redirect_stdout(io.StringIO()) as stream:
                self.assertEqual(
                    repo.run_tests(
                        self.workspace,
                        self.run,
                        command,
                        reuse_pass=True,
                        reviewed_source=True,
                    ),
                    0,
                )
            return json.loads(stream.getvalue().splitlines()[0])

        first = verify()
        marker.unlink()
        candidate = repo.git(self.workspace, "rev-parse", "HEAD")
        docs = Path(repo.task_docs(self.run))
        qa = docs / "qa/round-4/acceptance.log"
        (self.workspace / qa).parent.mkdir(parents=True)
        (self.workspace / qa).write_text("Accepted on this version")
        (self.workspace / docs / "pr.md").write_text("Delivery summary")
        self.run["previous_results"] = [
            {
                "seq": 2,
                "node_id": "tests",
                "status": "completed",
                "result": {"route": "next"},
                "connector_receipt": {
                    "kind": "command",
                    "exit_code": 0,
                    "log": {"truncated": False},
                    "output": json.dumps(first),
                },
            },
            {
                "seq": 3,
                "node_id": "code_review",
                "status": "completed",
                "result": {"route": "next"},
                "connector_receipt": {
                    "kind": "command",
                    "exit_code": 0,
                    "log": {"truncated": False},
                    "output": json.dumps(
                        {
                            "candidate": candidate,
                            "source_unchanged": True,
                            "exit_code": 0,
                        }
                    ),
                },
            },
            {
                "seq": 4,
                "node_id": "qa",
                "status": "completed",
                "result": {"route": "next", "artifacts": [qa.as_posix()]},
            },
        ]
        reused = verify()
        self.assertEqual(reused["original_seq"], 2)
        self.assertEqual(reused["fixed_test_input"], first["fixed_test_input"])
        self.assertFalse(marker.exists())
        (self.workspace / "README.md").write_text("Changed input")
        self.assertEqual(verify()["mode"], "executed")
        self.assertTrue(marker.is_file())
        marker.unlink()
        (self.workspace / "README.md").write_text("Example\n")
        (self.workspace / docs / "stray.txt").write_text("Undeclared input")
        self.assertEqual(verify()["mode"], "executed")
        self.assertTrue(marker.is_file())

    def test_verification_uses_only_the_requested_suite(self):
        marker = self.root / "suites"

        def command(suite):
            return [
                sys.executable,
                "-c",
                "from pathlib import Path; p=Path("
                + repr(str(marker))
                + "); p.open('a').write("
                + repr(suite + "\n")
                + ")",
            ]

        self.run["parameters"] = {"test_scope": "quick"}
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            self.assertEqual(
                repo.run_tests(
                    self.workspace,
                    self.run,
                    command("full"),
                    reuse_pass=True,
                    quick_command=command("quick"),
                ),
                0,
            )
        self.assertEqual(
            json.loads(stream.getvalue().splitlines()[0])["test_scope"], "quick"
        )
        self.run["previous_results"] = [
            {
                "seq": 1,
                "node_id": "tests",
                "status": "completed",
                "result": {"route": "next"},
                "connector_receipt": {
                    "kind": "command",
                    "exit_code": 0,
                    "log": {"truncated": False},
                    "output": stream.getvalue(),
                },
            }
        ]
        self.run["parameters"] = {}
        with contextlib.redirect_stdout(io.StringIO()) as stream:
            self.assertEqual(
                repo.run_tests(
                    self.workspace,
                    self.run,
                    command("full"),
                    reuse_pass=True,
                    quick_command=command("quick"),
                ),
                0,
            )
        self.assertEqual(
            json.loads(stream.getvalue().splitlines()[0])["mode"], "executed"
        )
        self.assertEqual(marker.read_text(), "quick\nfull\n")
        self.run["parameters"] = {"test_scope": "quick"}
        with self.assertRaises(ValueError):
            repo.run_tests(self.workspace, self.run, command("full"))

        self.run["parameters"] = {"test_scope": "full"}
        with contextlib.redirect_stdout(io.StringIO()) as stream:
            self.assertEqual(
                repo.run_tests(
                    self.workspace,
                    self.run,
                    command("incremental"),
                    reuse_pass=True,
                    incremental=True,
                ),
                0,
            )
        self.assertEqual(
            json.loads(stream.getvalue().splitlines()[0])["test_scope"], "incremental"
        )
        self.assertEqual(marker.read_text(), "quick\nfull\nincremental\n")

    def test_incremental_runner_receives_prepared_base_and_never_reuses_another_base(
        self,
    ):
        baseline = repo.git(self.workspace, "rev-parse", "HEAD")
        (self.workspace / "README.md").write_text("Candidate\n")
        repo.git(self.workspace, "commit", "-am", "candidate")
        candidate = repo.git(self.workspace, "rev-parse", "HEAD")
        marker = self.root / "selected"
        command = [
            sys.executable,
            "-c",
            (
                "from pathlib import Path; import os; "
                f"path = Path({str(marker)!r}); "
                "with_input = os.environ['HARNESS_BASE_COMMIT'] + ' ' + os.environ['HARNESS_TASK_DOCUMENTS']; "
                "path.open('a').write(with_input + '\\n')"
            ),
        ]

        def prepared(head, *, integrated=None):
            payload = {"head": head}
            if integrated:
                payload["integration_base"] = integrated
            return {
                "seq": 1,
                "node_id": "prepare",
                "status": "completed",
                "connector_receipt": {
                    "exit_code": 0,
                    "log": {"truncated": False},
                    "output": json.dumps(payload),
                },
            }

        def execute():
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(
                    repo.run_tests(
                        self.workspace,
                        self.run,
                        command,
                        incremental=True,
                        reuse_pass=True,
                    ),
                    0,
                )
            return json.loads(out.getvalue().splitlines()[0])

        self.run["previous_results"] = [prepared(baseline)]
        with patch.dict(os.environ, {"HARNESS_BASE_COMMIT": "untrusted"}):
            original = execute()
        self.assertEqual(original["base_commit"], baseline)
        self.run["previous_results"].append(
            {
                "seq": 2,
                "node_id": "tests",
                "status": "completed",
                "result": {"route": "next"},
                "connector_receipt": {
                    "kind": "command",
                    "exit_code": 0,
                    "log": {"truncated": False},
                    "output": json.dumps(original),
                },
            }
        )
        self.assertEqual(execute()["original_seq"], 2)
        self.run["previous_results"].append(prepared(baseline, integrated=candidate))
        self.assertEqual(execute()["mode"], "executed")
        docs = repo.task_docs(self.run)
        self.assertEqual(
            marker.read_text().splitlines(),
            [f"{baseline} {docs}", f"{candidate} {docs}"],
        )

    def test_prepare_keeps_exported_command_logs_out_of_git_inventory(self):
        exclude = self.workspace / ".git/info/exclude"
        exclude.write_bytes(b"/existing-local-file")
        repo.prepare(self.workspace, self.run, "main")
        output = self.workspace / "workflow-output" / self.run["run_id"]
        output.mkdir(parents=True)
        exported = output / "command-12.log"
        exported.write_text("redacted retained output\n")
        note = output / "notes.md"
        note.write_text("user-authored note\n")

        # Resuming the same task must leave the export readable locally.
        receipt = repo.prepare(self.workspace, self.run, "main")
        self.assertTrue(receipt["continued"])
        self.assertEqual(exported.read_text(), "redacted retained output\n")
        self.assertEqual(
            exclude.read_text().splitlines(),
            [
                "/existing-local-file",
                f"/workflow-output/{self.run['run_id']}/command-*.log",
            ],
        )
        self.assertEqual(
            repo.git(self.workspace, "ls-files", "--others", "--exclude-standard"),
            note.relative_to(self.workspace).as_posix(),
        )
        tracked = self.workspace / "README.md"
        tracked.write_text("changed product source\n")
        self.assertEqual(repo.git(self.workspace, "diff", "--name-only"), "README.md")

    def test_prepare_and_publish_preserve_main_and_reject_wrong_branch(self):
        repo.prepare(self.workspace, self.run, "main")
        (self.workspace / "feature.txt").write_text("implemented\n")
        docs = self.workspace / "docs/workflow"
        docs.mkdir(parents=True)
        (docs / "qa.md").write_text("Validation evidence\n")
        (docs / "pr.md").write_text("Background and behavior\n")
        repo.publish(self.workspace, self.run)
        self.assertEqual(
            repo.git(self.workspace, "show", "origin/main:README.md"), "Example"
        )
        self.assertEqual(
            repo.git(
                self.workspace, "show", "origin/workflow/" + "a" * 32 + ":feature.txt"
            ),
            "implemented",
        )
        original = repo.git(self.workspace, "rev-parse", "HEAD")
        repo.publish(self.workspace, self.run)
        self.assertEqual(repo.git(self.workspace, "rev-parse", "HEAD"), original)
        repo.git(self.workspace, "checkout", "main")
        with self.assertRaises(ValueError):
            repo.publish(self.workspace, self.run)

    def published_task(self):
        repo.prepare(self.workspace, self.run, "main")
        (self.workspace / "feature.txt").write_text("task change\n")
        repo.git(self.workspace, "add", "feature.txt")
        repo.git(self.workspace, "commit", "-m", "task")
        head = repo.git(self.workspace, "rev-parse", "HEAD")
        self.run["previous_results"] = [
            {
                "node_id": "publish",
                "status": "completed",
                "connector_receipt": {
                    "exit_code": 0,
                    "output": json.dumps(
                        {
                            "branch": repo.branch_for(self.run),
                            "head": head,
                            "pushed": True,
                        }
                    ),
                },
            }
        ]
        repo.git(self.workspace, "checkout", "main")
        (self.workspace / "upstream.txt").write_text("upstream change\n")
        repo.git(self.workspace, "add", "upstream.txt")
        repo.git(self.workspace, "commit", "-m", "upstream")
        base = repo.git(self.workspace, "rev-parse", "HEAD")
        repo.git(self.workspace, "push", "origin", "main")
        repo.git(self.workspace, "checkout", repo.branch_for(self.run))
        return head, base

    def test_published_prepare_integrates_base_without_committing_and_is_repeatable(
        self,
    ):
        head, base = self.published_task()
        directory = self.workspace / repo.task_docs(self.run)
        directory.mkdir(parents=True)
        evidence = directory / "blocked.md"
        evidence.write_text("Original native failure\n")
        receipt = repo.prepare(self.workspace, self.run, "main", True)
        self.assertTrue((self.workspace / "upstream.txt").is_file())
        self.assertEqual(repo.git(self.workspace, "rev-parse", "HEAD"), head)
        self.assertEqual(repo.git(self.workspace, "rev-parse", "MERGE_HEAD"), base)
        self.assertEqual(receipt["integration_base"], base)
        self.assertEqual(
            repo.prepare(self.workspace, self.run, "main", True)["integration_base"],
            base,
        )
        self.assertEqual(evidence.read_text(), "Original native failure\n")

    def test_published_prepare_rejects_dirty_product_without_overwriting(self):
        head, _ = self.published_task()
        (self.workspace / "feature.txt").write_text("unfinished product work\n")
        with self.assertRaisesRegex(ValueError, "uncommitted"):
            repo.prepare(self.workspace, self.run, "main")
        self.assertEqual(repo.git(self.workspace, "rev-parse", "HEAD"), head)
        self.assertEqual(
            (self.workspace / "feature.txt").read_text(), "unfinished product work\n"
        )

    def test_unpublished_prepare_continuation_preserves_legacy_behavior(self):
        repo.prepare(self.workspace, self.run, "main")
        (self.workspace / "README.md").write_text("unfinished\n")
        receipt = repo.prepare(self.workspace, self.run, "main")
        self.assertTrue(receipt["continued"])
        self.assertEqual((self.workspace / "README.md").read_text(), "unfinished\n")

    def test_prepare_conflict_preserves_files_and_cannot_publish_unresolved(self):
        head, _ = self.published_task()
        repo.git(self.workspace, "checkout", "main")
        (self.workspace / "feature.txt").write_text("opposite upstream change\n")
        repo.git(self.workspace, "add", "feature.txt")
        repo.git(self.workspace, "commit", "-m", "conflicting upstream")
        base = repo.git(self.workspace, "rev-parse", "HEAD")
        repo.git(self.workspace, "push", "origin", "main")
        repo.git(self.workspace, "checkout", repo.branch_for(self.run))
        receipt = repo.prepare(self.workspace, self.run, "main")
        self.assertEqual(receipt["integration_conflicts"], ["feature.txt"])
        self.assertEqual(repo.git(self.workspace, "rev-parse", "HEAD"), head)
        self.assertEqual(repo.git(self.workspace, "rev-parse", "MERGE_HEAD"), base)
        self.assertEqual(
            repo.git(self.workspace, "diff", "--name-only", "--diff-filter=U"),
            "feature.txt",
        )
        self.assertEqual(
            repo.prepare(self.workspace, self.run, "main")["integration_conflicts"],
            ["feature.txt"],
        )
        docs = self.workspace / "docs/workflow"
        docs.mkdir(parents=True)
        (docs / "qa.md").write_text("Evidence")
        (docs / "pr.md").write_text("Report")
        with self.assertRaisesRegex(ValueError, "conflicts"):
            repo.publish(self.workspace, self.run)
        with self.assertRaises(subprocess.CalledProcessError):
            repo.run_tests(self.workspace, self.run, ["python3", "-c", "pass"])
        (self.workspace / "feature.txt").write_text("resolved by development\n")
        self.assertEqual(
            repo.run_tests(self.workspace, self.run, ["python3", "-c", "pass"]), 0
        )
        self.assertEqual(
            repo.git(self.workspace, "diff", "--name-only", "--diff-filter=U"), ""
        )
        repo.publish(self.workspace, self.run)
        self.assertEqual(repo.git(self.workspace, "rev-parse", "HEAD^2"), base)

    def test_conflict_paths_are_literal_and_do_not_stage_unrelated_files(self):
        name = ":(glob)*"
        (self.workspace / name).write_text("initial\n")
        repo.git(self.workspace, "add", ".")
        repo.git(self.workspace, "commit", "-m", "literal filename")
        repo.git(self.workspace, "push", "origin", "main")
        head, _ = self.published_task()
        (self.workspace / name).write_text("task\n")
        repo.git(self.workspace, "--literal-pathspecs", "add", "--", name)
        repo.git(self.workspace, "commit", "-m", "task literal change")
        self.run["previous_results"][0]["connector_receipt"]["output"] = json.dumps(
            {
                "branch": repo.branch_for(self.run),
                "head": repo.git(self.workspace, "rev-parse", "HEAD"),
                "pushed": True,
            }
        )
        repo.git(self.workspace, "checkout", "main")
        (self.workspace / name).write_text("upstream\n")
        repo.git(self.workspace, "--literal-pathspecs", "add", "--", name)
        repo.git(self.workspace, "commit", "-m", "upstream literal change")
        repo.git(self.workspace, "push", "origin", "main")
        repo.git(self.workspace, "checkout", repo.branch_for(self.run))
        self.assertEqual(
            repo.prepare(self.workspace, self.run, "main")["integration_conflicts"],
            [name],
        )
        (self.workspace / name).write_text("resolved\n")
        (self.workspace / "unrelated.txt").write_text("must remain unstaged\n")
        self.assertEqual(
            repo.run_tests(self.workspace, self.run, ["python3", "-c", "pass"]), 0
        )
        self.assertNotIn(
            "unrelated.txt", repo.git(self.workspace, "diff", "--cached", "--name-only")
        )
        self.assertIn(
            "unrelated.txt",
            repo.git(self.workspace, "ls-files", "--others", "--exclude-standard"),
        )

    def test_publication_commits_pending_merge_and_preserves_both_parents(self):
        head, base = self.published_task()
        repo.prepare(self.workspace, self.run, "main")
        docs = self.workspace / "docs/workflow"
        docs.mkdir(parents=True)
        (docs / "qa.md").write_text("Joint evidence")
        (docs / "pr.md").write_text("Joint report")
        receipt = repo.publish(self.workspace, self.run)
        self.assertEqual(repo.git(self.workspace, "rev-parse", "HEAD^1"), head)
        self.assertEqual(repo.git(self.workspace, "rev-parse", "HEAD^2"), base)
        self.assertEqual(
            repo.git(
                self.workspace, "rev-parse", "origin/" + repo.branch_for(self.run)
            ),
            receipt["head"],
        )
        repo.publish(self.workspace, self.run)
        self.assertEqual(repo.git(self.workspace, "rev-parse", "HEAD"), receipt["head"])

    def test_publish_finishes_equal_tree_merge_without_new_content(self):
        repo.prepare(self.workspace, self.run, "main")
        docs = self.workspace / "docs/workflow"
        docs.mkdir(parents=True)
        (docs / "qa.md").write_text("Evidence")
        (docs / "pr.md").write_text("Report")
        repo.git(self.workspace, "add", "docs")
        repo.git(self.workspace, "commit", "-m", "task documents")
        head = repo.git(self.workspace, "rev-parse", "HEAD")
        self.run["previous_results"] = [
            {
                "node_id": "publish",
                "status": "completed",
                "connector_receipt": {
                    "exit_code": 0,
                    "output": json.dumps(
                        {
                            "branch": repo.branch_for(self.run),
                            "head": head,
                            "pushed": True,
                        }
                    ),
                },
            }
        ]
        repo.git(self.workspace, "checkout", "main")
        repo.git(self.workspace, "cherry-pick", "--no-commit", head)
        repo.git(self.workspace, "commit", "-m", "same upstream content")
        base = repo.git(self.workspace, "rev-parse", "HEAD")
        repo.git(self.workspace, "push", "origin", "main")
        repo.git(self.workspace, "checkout", repo.branch_for(self.run))
        repo.prepare(self.workspace, self.run, "main")
        self.assertEqual(repo.git(self.workspace, "diff", "HEAD", "--name-only"), "")
        receipt = repo.publish(self.workspace, self.run)
        self.assertNotEqual(receipt["head"], head)
        self.assertEqual(repo.git(self.workspace, "rev-parse", "HEAD^2"), base)

    def test_failed_publication_does_not_fall_back_to_unpublished_continuation(self):
        self.published_task()
        self.run["previous_results"].append(
            {
                "node_id": "publish",
                "status": "failed",
                "connector_receipt": {"exit_code": 1},
            }
        )
        (self.workspace / "feature.txt").write_text("unfinished\n")
        with self.assertRaisesRegex(ValueError, "publication"):
            repo.prepare(self.workspace, self.run, "main")

    def test_staged_task_evidence_is_rejected_before_merge_without_losing_content(self):
        head, _ = self.published_task()
        directory = self.workspace / repo.task_docs(self.run)
        directory.mkdir(parents=True)
        (directory / "blocked.md").write_text("Failure evidence")
        repo.git(self.workspace, "add", str(directory.relative_to(self.workspace)))
        with self.assertRaisesRegex(ValueError, "staged"):
            repo.prepare(self.workspace, self.run, "main")
        self.assertEqual(repo.git(self.workspace, "rev-parse", "HEAD"), head)
        self.assertEqual((directory / "blocked.md").read_text(), "Failure evidence")

    def test_task_artifacts_use_skill_filenames_and_do_not_overwrite_other_runs(self):
        receipt = repo.prepare(self.workspace, self.run, "main", True)
        directory = self.workspace / receipt["document_root"]
        directory.mkdir(parents=True)
        other = self.workspace / "docs/workflow/runs" / ("b" * 32)
        other.mkdir()
        (other / "acceptance-matrix.md").write_text("Other task evidence")
        artifact = directory / "verification" / "acceptance-matrix.md"
        artifact.parent.mkdir()
        artifact.write_text("Actual Skill report")
        (directory / "pr.md").write_text("PR delivery")
        self.run["previous_results"] = [
            {
                "node_id": "qa",
                "status": "completed",
                "result": {
                    "route": "next",
                    "artifacts": [str(artifact.relative_to(self.workspace))],
                },
            }
        ]
        repo.publish(self.workspace, self.run, True)
        self.assertEqual(
            (other / "acceptance-matrix.md").read_text(), "Other task evidence"
        )
        self.assertFalse((directory / "qa.md").exists())
        self.assertEqual(
            repo.prepare(self.workspace, self.run, "main", True)["document_root"],
            receipt["document_root"],
        )
        self.run["previous_results"][0]["result"]["artifacts"] = [
            str((other / "acceptance-matrix.md").relative_to(self.workspace))
        ]
        with self.assertRaisesRegex(ValueError, "this task"):
            repo.publish(self.workspace, self.run, True)

    def test_two_task_branches_merge_without_document_conflicts(self):
        branches = []
        for identity in ("a" * 32, "b" * 32):
            repo.git(self.workspace, "checkout", "main")
            run = {**self.run, "run_id": identity}
            prepared = repo.prepare(self.workspace, run, "main", True)
            directory = self.workspace / prepared["document_root"]
            directory.mkdir(parents=True)
            report = directory / "acceptance-matrix.md"
            report.write_text("Evidence for " + identity)
            (directory / "pr.md").write_text("Delivery for " + identity)
            run["previous_results"] = [
                {
                    "node_id": "qa",
                    "status": "completed",
                    "result": {
                        "route": "next",
                        "artifacts": [str(report.relative_to(self.workspace))],
                    },
                }
            ]
            repo.publish(self.workspace, run, True)
            branches.append(prepared["branch"])
        repo.git(self.workspace, "checkout", "main")
        for branch in branches:
            repo.git(self.workspace, "merge", "--no-edit", branch)
        for identity in ("a" * 32, "b" * 32):
            self.assertEqual(
                (
                    self.workspace
                    / "docs/workflow/runs"
                    / identity
                    / "acceptance-matrix.md"
                ).read_text(),
                "Evidence for " + identity,
            )
        self.assertEqual(
            repo.git(self.workspace, "diff", "--name-only", "--diff-filter=U"), ""
        )

    def test_publication_rejects_missing_or_newer_failed_qa(self):
        repo.prepare(self.workspace, self.run, "main", True)
        with self.assertRaisesRegex(ValueError, "QA handoff"):
            repo.publish(self.workspace, self.run, True)
        self.run["previous_results"] = [
            {
                "node_id": "qa",
                "status": "completed",
                "result": {"route": "next", "artifacts": ["old.md"]},
            },
            {
                "node_id": "qa",
                "status": "completed",
                "result": {"route": "development"},
            },
        ]
        with self.assertRaisesRegex(ValueError, "QA handoff"):
            repo.publish(self.workspace, self.run, True)

    def test_private_markers_in_binary_attachments_are_rejected(self):
        data = b"\x89PNG\x00" + b"\xff" * 300000
        repo.check_publish_blob("check.png", data)
        for marker in (
            b"-----BEGIN " + b"EC PRIVATE KEY-----",
            b"gh" + b"s_" + b"0" * 30,
            b"github_" + b"pat_" + b"_" * 30,
        ):
            with (
                self.subTest(kind=marker[:3]),
                self.assertRaisesRegex(ValueError, "Potential private credential"),
            ):
                repo.check_publish_blob("check.png", data + marker)

    def test_dirty_initial_workspace_and_secret_are_rejected(self):
        (self.workspace / "leftover.txt").write_text("preserve me")
        with self.assertRaises(ValueError):
            repo.prepare(self.workspace, self.run, "main")
        self.assertEqual((self.workspace / "leftover.txt").read_text(), "preserve me")
        (self.workspace / "leftover.txt").unlink()
        repo.prepare(self.workspace, self.run, "main")
        (self.workspace / ".env").write_text("PASSWORD=private")
        with self.assertRaises(ValueError):
            repo.check_publish_files(self.workspace)
        self.assertEqual(
            repo.git(self.workspace, "diff", "--cached", "--name-only"), ""
        )

    def test_existing_trellis_version_is_checked_before_project_scripts(self):
        trellis = self.workspace / ".trellis"
        (trellis / "scripts").mkdir(parents=True)
        script = trellis / "scripts/get_context.py"
        script.write_text("raise RuntimeError('outdated script must not run')\n")
        (trellis / ".version").write_text("0.5.0")
        cli = self.root / "trellis"
        cli.write_text("#!/usr/bin/env python3\nprint('0.6.15')\n")
        cli.chmod(0o700)
        with self.assertRaisesRegex(ValueError, "project.*version"):
            repo.prepare_trellis(self.workspace, str(cli), "0.6.15")
        self.assertEqual((trellis / ".version").read_text(), "0.5.0")

    def test_trellis_project_context_does_not_receive_git_write_token(self):
        trellis = self.workspace / ".trellis"
        (trellis / "scripts").mkdir(parents=True)
        (trellis / ".version").write_text("0.6.15")
        (trellis / "scripts/get_context.py").write_text(
            "import os\nassert 'GH_TOKEN' not in os.environ\n"
        )
        cli = self.root / "trellis"
        cli.write_text("#!/usr/bin/env python3\nprint('0.6.15')\n")
        cli.chmod(0o700)
        with patch.dict(os.environ, {"GH_TOKEN": "unit-test-only"}):
            result = repo.prepare_trellis(self.workspace, str(cli), "0.6.15")
            self.assertEqual(os.environ["GH_TOKEN"], "unit-test-only")
        self.assertFalse(result["initialized"])
        self.assertEqual(result["version"], "0.6.15")

    def test_remote_identity_normalizes_only_github_ssh_and_https(self):
        self.assertEqual(
            repo.remote_repository("git@github.com:owner/repo.git"), "owner/repo"
        )
        self.assertEqual(
            repo.remote_repository("https://github.com/owner/repo.git"), "owner/repo"
        )
        for value in [
            "https://secret@github.com/owner/repo",
            "https://evil.example/owner/repo",
            "../local",
        ]:
            with self.assertRaises(ValueError):
                repo.remote_repository(value)

    def test_material_drift_blocks_publish_and_private_inputs_never_enter_commit(self):
        import hashlib
        import json

        import materials
        from materials_test import REPOSITORY, bundle

        raw = bundle()
        self.run["parameters"] = {
            "material": json.dumps(
                {
                    "url": "https://api.github.com/repos/example/product/releases/assets/123",
                    "sha256": hashlib.sha256(raw).hexdigest(),
                    "version": "v1",
                }
            )
        }
        repo.prepare(self.workspace, self.run, "main")
        with patch.object(
            materials, "download", side_effect=lambda d, p: p.write_bytes(raw)
        ):
            receipt = repo.prepare_material(self.workspace, self.run, REPOSITORY)
        docs = self.workspace / "docs/workflow"
        docs.mkdir(parents=True)
        (docs / "qa.md").write_text("Independent QA")
        (docs / "pr.md").write_text("Delivery")
        original = repo.git(self.workspace, "rev-parse", "HEAD")
        source = self.workspace / receipt["root"] / "docs/prd.md"
        source.write_text("modified input")
        with self.assertRaises(ValueError):
            repo.publish(self.workspace, self.run, materials=True)
        self.assertEqual(repo.git(self.workspace, "rev-parse", "HEAD"), original)
        source.write_bytes(b"Actual requirements")
        repo.publish(self.workspace, self.run, materials=True)
        committed = repo.git(
            self.workspace, "ls-tree", "-r", "--name-only", "HEAD"
        ).splitlines()
        self.assertIn(".gitignore", committed)
        self.assertFalse(any(x.startswith(".workflow-input/") for x in committed))


class MaterialCommandTest(unittest.TestCase):
    def test_fixed_tests_verify_input_before_running_project_command(self):
        import json
        import sys

        import materials
        from materials_test import REPOSITORY, bundle

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            raw = bundle()
            import hashlib

            run = {
                "run_id": "a" * 32,
                "parameters": {
                    "material": json.dumps(
                        {
                            "url": "https://api.github.com/repos/example/product/releases/assets/123",
                            "sha256": hashlib.sha256(raw).hexdigest(),
                            "version": "v1",
                        }
                    )
                },
            }
            with patch.object(
                materials, "download", side_effect=lambda d, p: p.write_bytes(raw)
            ):
                receipt = materials.install_material(workspace, run, REPOSITORY)
            cmd = [
                sys.executable,
                "-c",
                "from pathlib import Path; Path('test-effects').write_text('ran')",
            ]
            (workspace / receipt["root"] / "docs/prd.md").write_text("changed")
            with self.assertRaises(ValueError):
                repo.run_tests(workspace, run, cmd)
            self.assertFalse((workspace / "test-effects").exists())
            (workspace / receipt["root"] / "docs/prd.md").write_bytes(
                b"Actual requirements"
            )
            self.assertEqual(repo.run_tests(workspace, run, cmd), 0)
            self.assertEqual((workspace / "test-effects").read_text(), "ran")
            self.assertEqual(
                repo.run_tests(
                    workspace, run, [sys.executable, "-c", "raise SystemExit(7)"]
                ),
                7,
            )


if __name__ == "__main__":
    unittest.main()
