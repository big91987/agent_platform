"""Boundary tests for event forwarding; not real GitHub/Agent acceptance."""

import copy
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock, patch

from github_entry import APIError, event_input, forward


class SharedIntakeTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.configs = []
        self.paths = []
        self.clients = []
        self.current = {}
        for route in ("legacy", "claude"):
            config = dict(
                repository="owner/repo",
                workflow_id=route,
                base_url="http://localhost",
                state_root=str(root / (route + "-state")),
                workspace_root=str(root / (route + "-work")),
            )
            if route == "claude":
                config["issue_label"] = "harness-claude"
            self.configs.append(config)
            path = root / (route + ".json")
            path.write_text(json.dumps(config))
            self.paths.append(path)
            client = Mock()

            def lookup(key, route=route):
                if route not in self.current:
                    raise APIError(404, "no run")
                return self.current[route]

            def start(workflow, *args, **kw):
                self.current[workflow] = dict(
                    id=workflow, status="running", workflow_id=workflow
                )
                return self.current[workflow]

            client.workflow_by_request.side_effect = lookup
            client.start_workflow.side_effect = start
            self.clients.append(client)
        self.issue = dict(
            id=123, number=7, title="Example", user={"login": "owner"}, state="open"
        )
        for name in ("notify", "prepare_workspace", "report_run"):
            patcher = patch("github_entry." + name)
            patcher.start()
            self.addCleanup(patcher.stop)

    def submit(self, index):
        return forward(
            self.configs[index],
            self.clients[index],
            7,
            legacy_config=self.paths[0] if index else None,
            claude_config=self.paths[1] if not index else None,
        )

    def issue_for(self, index):
        return dict(self.issue, labels=[{"name": "harness-claude"}] if index else [])

    def check_transition(self, first):
        with patch("github_entry.github", return_value=self.issue_for(first)):
            self.assertEqual(self.submit(first), self.submit(first))
        with patch("github_entry.github", return_value=self.issue_for(1 - first)):
            with self.assertRaisesRegex(ValueError, "existing Run"):
                self.submit(1 - first)
        self.assertEqual(sum(c.start_workflow.call_count for c in self.clients), 1)

    def test_claude_then_legacy(self):
        self.check_transition(1)

    def test_legacy_then_claude(self):
        self.check_transition(0)

    def submit_with_retired_legacy(self, cutoff, workflow_state="disabled_manually"):
        self.paths[0].write_text(
            json.dumps({"repository": "owner/repo", "retired_through_issue": cutoff})
        )

        def read(path):
            if path == "repos/owner/repo/issues/7":
                return self.issue_for(1)
            self.assertEqual(
                path, "repos/owner/repo/actions/workflows/agent-platform-entry.yml"
            )
            return {
                "state": workflow_state,
                "path": ".github/workflows/agent-platform-entry.yml",
            }

        with patch("github_entry.github", side_effect=read):
            return self.submit(1)

    def test_retired_legacy_allows_new_issue_and_deduplicates_retry(self):
        self.assertEqual(
            self.submit_with_retired_legacy(6), self.submit_with_retired_legacy(6)
        )
        self.clients[1].start_workflow.assert_called_once()

    def test_retired_legacy_protects_older_issue_without_an_accepted_run(self):
        with self.assertRaisesRegex(ValueError, "before the legacy entry was retired"):
            self.submit_with_retired_legacy(7)
        self.clients[1].start_workflow.assert_not_called()

    def test_retired_legacy_reuses_already_accepted_older_issue(self):
        with patch("github_entry.github", return_value=self.issue_for(1)):
            accepted = self.submit(1)
        self.assertEqual(accepted, self.submit_with_retired_legacy(7))
        self.clients[1].start_workflow.assert_called_once()

    def test_retired_legacy_rejects_while_github_workflow_is_active(self):
        with self.assertRaisesRegex(
            ValueError, "still active or could not be verified"
        ):
            self.submit_with_retired_legacy(6, workflow_state="active")
        self.clients[1].start_workflow.assert_not_called()

    def test_existing_or_uncertain_private_receipts_prevent_cross_service_intake(self):
        for first in (0, 1):
            state = Path(self.configs[first]["state_root"])
            state.mkdir(exist_ok=True)
            with patch("github_entry.github", return_value=self.issue_for(1 - first)):
                for suffix in ("-start.json", "-run.json"):
                    receipt = state / ("123" + suffix)
                    receipt.write_text("{}")
                    with self.assertRaisesRegex(ValueError, "existing Run"):
                        self.submit(1 - first)
                    receipt.unlink()
        for client in self.clients:
            client.workflow_by_request.assert_not_called()

    def test_concurrent_label_transition_only_starts_one_service(self):
        barrier = Barrier(2)

        def transport(config):
            def read_issue(*args):
                barrier.wait(timeout=4)
                return self.issue_for(config["workflow_id"] == "claude")

            return read_issue

        with (
            patch("github_entry.configured_github_call", side_effect=transport),
            ThreadPoolExecutor(2) as pool,
        ):
            futures = [pool.submit(self.submit, i) for i in (0, 1)]
            errors = [f.exception(timeout=8) for f in futures]
        self.assertEqual(len(self.current), 1)
        self.assertEqual(sum(error is None for error in errors), 1)
        self.assertIn("existing Run", str(next(e for e in errors if e)))


class FailureDiagnosticTest(unittest.TestCase):
    def test_github_http_failure_keeps_status_without_response_or_arguments(self):
        import subprocess

        from github_entry import failure_diagnostic

        failure = subprocess.CalledProcessError(
            1,
            ["gh", "api", "private-argument"],
            output="private-body",
            stderr="gh: private-token (HTTP 403)",
        )
        message = failure_diagnostic(failure)
        self.assertIn("HTTP 403", message)
        self.assertNotIn("private", message)
        failure.stderr = "gh: rejected value contains HTTP 200 (HTTP 403)"
        self.assertIn("HTTP 403", failure_diagnostic(failure))
        self.assertNotIn("HTTP 200", failure_diagnostic(failure))

    def test_transport_failure_does_not_guess_http_or_expose_endpoint(self):
        import subprocess

        from github_entry import failure_diagnostic

        failure = subprocess.CalledProcessError(
            1,
            ["gh", "api", "private-argument"],
            stderr="proxyconnect tcp: dial tcp private-endpoint: connect: connection refused",
        )
        self.assertIn("transport", failure_diagnostic(failure))
        failure.stderr = "unrecognized private details"
        self.assertIn("unknown", failure_diagnostic(failure))
        self.assertNotIn("private", failure_diagnostic(failure))


class EventInputTest(unittest.TestCase):
    def setUp(self):
        self.config = {"repository": "owner/repo"}
        self.env = {
            "GITHUB_REPOSITORY": "owner/repo",
            "GITHUB_ACTOR": "owner",
            "GITHUB_TRIGGERING_ACTOR": "owner",
            "GITHUB_EVENT_NAME": "issues",
        }
        self.event = {
            "action": "opened",
            "repository": {"full_name": "owner/repo"},
            "sender": {"login": "owner"},
            "issue": {"number": 7, "id": 123, "user": {"login": "owner"}},
        }

    def test_open_issue_is_the_entry_not_a_new_issue(self):
        self.assertEqual(event_input(self.config, self.env, self.event), (7, 0))

    def test_claude_form_dispatches_once_and_late_label_still_works(self):
        from install_github_entry import render_workflow

        # GitHub emits opened plus labeled for each label on a new Issue.
        template = render_workflow("claude", "he-intake").decode()
        types = (
            template.split("  issues:", 1)[1].split("types: [", 1)[1].split("]", 1)[0]
        )
        enabled = {name.strip() for name in types.split(",")}
        label = {"name": "harness-claude"}
        config = dict(self.config, issue_label=label["name"])
        issue = dict(self.event["issue"], labels=[label])
        opened = dict(self.event, issue=issue)
        labeled = dict(opened, action="labeled", label=label)

        def submissions(*events):
            return [
                request
                for event in events
                if event["action"] in enabled
                and (request := event_input(config, self.env, event)) is not None
            ]

        self.assertEqual(submissions(opened, labeled), [(7, 0)])
        self.assertEqual(submissions(self.event, labeled), [(7, 0)])
        self.assertEqual(submissions(dict(labeled, label={"name": "triaged"})), [])
        # A queued workflow from the previous installation can still be read.
        self.assertEqual(event_input(config, self.env, opened), (7, 0))

    def test_platform_created_issue_is_not_a_second_development_request(self):
        self.event["issue"]["body"] = (
            "验收任务\n<!-- agent-platform:" + "a" * 32 + ":1 -->"
        )
        self.assertIsNone(event_input(self.config, self.env, self.event))

    def test_rejects_wrong_repository_actor_and_pr(self):
        for field, value in [
            ("GITHUB_REPOSITORY", "evil/repo"),
            ("GITHUB_ACTOR", "stranger"),
            ("GITHUB_TRIGGERING_ACTOR", "stranger"),
        ]:
            env = {**self.env, field: value}
            with self.assertRaises(ValueError):
                event_input(self.config, env, self.event)
        event = copy.deepcopy(self.event)
        event["issue"]["pull_request"] = {}
        with self.assertRaises(ValueError):
            event_input(self.config, self.env, event)

    def test_comment_requires_human_owner_and_ignores_platform_output(self):
        self.env["GITHUB_EVENT_NAME"] = "issue_comment"
        self.event.update(
            action="created",
            comment={
                "id": 11,
                "body": "实际应该这样",
                "user": {"login": "owner", "type": "User"},
            },
        )
        self.assertEqual(event_input(self.config, self.env, self.event), (7, 11))
        for marker in (
            "<!-- agent-platform:run -->",
            "<!-- agent-platform-hook:receipt -->",
        ):
            self.event["comment"]["body"] = "自动回执 " + marker
            self.assertIsNone(event_input(self.config, self.env, self.event))
        self.event["comment"]["body"] = "请修改"
        self.event["comment"]["user"]["login"] = "stranger"
        with self.assertRaises(ValueError):
            event_input(self.config, self.env, self.event)


class WorkspaceTest(unittest.TestCase):
    def test_failed_cache_download_leaves_no_checkout_and_can_retry(self):
        import subprocess
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        from github_entry import prepare_workspace

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            work = root / "work"
            work.mkdir()
            state = root / "private"
            config = {
                "repository": "owner/repo",
                "workspace_root": str(work),
                "state_root": str(state),
                "git_proxy": "http://localhost:12345",
            }
            downloads = []

            def run(argv, **kwargs):
                if "clone" not in argv:
                    return
                if "--bare" in argv:
                    downloads.append(argv)
                    if len(downloads) == 1:
                        Path(argv[-1]).mkdir()
                        raise subprocess.CalledProcessError(1, argv)
                Path(argv[-1]).mkdir()

            with patch("github_entry.subprocess.run", side_effect=run):
                with self.assertRaises(subprocess.CalledProcessError):
                    prepare_workspace(config, 123)
                self.assertEqual(list(work.iterdir()), [])
                self.assertFalse((state / "checkout.git").exists())
                result = prepare_workspace(config, 123)
            self.assertTrue(result.is_dir())
            self.assertIn("http.proxy=http://localhost:12345", downloads[-1])

    def test_new_issue_reuses_objects_and_checks_out_updated_remote_base(self):
        import os
        import subprocess
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        from github_entry import prepare_workspace

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            work = root / "work"
            work.mkdir()
            upstream = root / "upstream"
            remote = "https://github.com/owner/repo.git"
            real_run = subprocess.run
            calls = []

            def git(*args):
                return subprocess.check_output(
                    ["git", "-C", str(upstream), *args],
                    text=True,
                    stderr=subprocess.PIPE,
                ).strip()

            real_run(["git", "init", "-q", "-b", "main", str(upstream)], check=True)
            git("config", "user.name", "Test")
            git("config", "user.email", "test@example.invalid")
            git("commit", "--allow-empty", "-qm", "initial")
            first = git("rev-parse", "HEAD")

            def record(argv, **kwargs):
                calls.append(argv)
                return real_run(argv, **kwargs)

            def fail_refresh(argv, **kwargs):
                if "fetch" in argv:
                    raise subprocess.CalledProcessError(1, argv)
                return record(argv, **kwargs)

            config = {
                "repository": "owner/repo",
                "workspace_root": str(work),
                "state_root": str(root / "private"),
            }
            env = {
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": f"url.{upstream.as_uri()}.insteadOf",
                "GIT_CONFIG_VALUE_0": remote,
            }
            with patch.dict(os.environ, env):
                with patch("github_entry.subprocess.run", side_effect=record):
                    issue_a = prepare_workspace(config, 123)
                    git("commit", "--allow-empty", "-qm", "advance main")
                    second = git("rev-parse", "HEAD")
                with patch("github_entry.subprocess.run", side_effect=fail_refresh):
                    with self.assertRaises(subprocess.CalledProcessError):
                        prepare_workspace(config, 124)
                    self.assertFalse((work / "github-issue-124").exists())
                with patch("github_entry.subprocess.run", side_effect=record):
                    issue_b = prepare_workspace(config, 124)

            def read(directory, *args):
                return subprocess.check_output(
                    ["git", "-C", str(directory), *args], text=True
                ).strip()

            self.assertEqual(read(issue_a, "rev-parse", "HEAD"), first)
            self.assertEqual(read(issue_b, "rev-parse", "HEAD"), second)
            self.assertEqual(read(issue_b, "rev-parse", "HEAD^"), first)
            self.assertEqual(
                read(issue_b, "config", "--get", "remote.origin.url"), remote
            )
            self.assertEqual(read(issue_b, "status", "--porcelain"), "")
            self.assertFalse((issue_b / ".git/objects/info/alternates").exists())
            self.assertEqual(
                sum("clone" in argv and remote in argv for argv in calls), 1
            )

    def test_transport_reconfiguration_uses_real_local_checkout_only(self):
        import subprocess
        import tempfile
        from pathlib import Path

        from github_entry import prepare_workspace

        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / "github-issue-123"
            subprocess.run(
                ["git", "init", str(directory)], check=True, capture_output=True
            )
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(directory),
                    "remote",
                    "add",
                    "origin",
                    "https://github.com/owner/repo.git",
                ],
                check=True,
            )
            config = {
                "repository": "owner/repo",
                "workspace_root": temporary,
                "git_proxy": "http://localhost:12345",
            }
            self.assertEqual(prepare_workspace(config, 123), directory.resolve())
            output = subprocess.check_output(
                [
                    "git",
                    "-C",
                    str(directory),
                    "config",
                    "--local",
                    "--get",
                    "http.proxy",
                ],
                text=True,
            )
            self.assertEqual(output.strip(), config["git_proxy"])
            config["git_proxy"] = ""
            prepare_workspace(config, 123)
            self.assertEqual(
                subprocess.check_output(
                    [
                        "git",
                        "-C",
                        str(directory),
                        "config",
                        "--local",
                        "--get",
                        "http.proxy",
                    ],
                    text=True,
                ).strip(),
                "",
            )
            config["git_proxy"] = "http://private:secret@localhost:12345"
            with self.assertRaises(ValueError):
                prepare_workspace(config, 123)


class ForwardTest(unittest.TestCase):
    def test_configured_proxy_applies_only_to_github_subprocesses(self):
        import json
        import os
        import subprocess
        import tempfile
        from pathlib import Path
        from unittest.mock import Mock, patch

        from github_entry import forward

        issue = {"number": 7, "id": 123, "user": {"login": "owner"}}
        client = Mock()
        client.workflow_by_request.return_value = {
            "id": "accepted",
            "status": "completed",
        }
        calls = []
        original_proxy = os.environ.get("HTTPS_PROXY")

        def run(argv, **kwargs):
            calls.append(kwargs)
            output = (
                "[]"
                if "--paginate" in argv
                else ("{}" if "--method" in argv else json.dumps(issue))
            )
            return subprocess.CompletedProcess(argv, 0, output, "")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = {
                "repository": "owner/repo",
                "state_root": str(root / "state"),
                "workspace_root": str(root / "work"),
                "base_url": "http://localhost",
                "git_proxy": "http://localhost:12345",
            }
            with patch("requirements.subprocess.run", side_effect=run):
                forward(config, client, 7)
            self.assertEqual(len(calls), 3)
            self.assertTrue(
                all(
                    c.get("env", {}).get("HTTPS_PROXY") == config["git_proxy"]
                    for c in calls
                )
            )
            self.assertEqual(os.environ.get("HTTPS_PROXY"), original_proxy)
            client.start_workflow.assert_not_called()

    def test_notification_failure_retains_accepted_run_link_without_restarting(self):
        import contextlib
        import io
        import json
        import os
        import subprocess
        import tempfile
        from pathlib import Path
        from unittest.mock import Mock, patch

        from github_entry import forward

        issue = {"number": 7, "id": 123, "user": {"login": "owner"}}
        client = Mock()
        client.workflow_by_request.return_value = {
            "id": "accepted",
            "status": "completed",
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = {
                "repository": "owner/repo",
                "state_root": str(root / "state"),
                "workspace_root": str(root / "work"),
                "base_url": "http://localhost",
            }
            summary = root / "summary.md"
            output = io.StringIO()
            with (
                patch("github_entry.github", return_value=issue),
                patch(
                    "github_entry.notify",
                    side_effect=subprocess.CalledProcessError(1, ["gh", "api"]),
                ),
                patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary)}),
                contextlib.redirect_stdout(output),
                self.assertRaises(subprocess.CalledProcessError),
            ):
                forward(config, client, 7)
            self.assertIn("accepted", output.getvalue())
            self.assertIn("http://localhost/workflow-runs/accepted", output.getvalue())
            self.assertIn("/workflow-runs/accepted", summary.read_text())
            self.assertEqual(
                json.loads((root / "state/123-run.json").read_text())["id"], "accepted"
            )
            client.start_workflow.assert_not_called()

    def test_dispatch_cannot_start_from_platform_generated_issue(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import Mock, patch

        from github_entry import forward

        issue = {
            "number": 7,
            "id": 123,
            "user": {"login": "owner"},
            "state": "open",
            "title": "validation",
            "body": "验收任务\n<!-- agent-platform:" + "a" * 32 + ":1 -->",
        }
        client = Mock()
        client.start_workflow.return_value = {"id": "duplicate", "status": "running"}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = {
                "repository": "owner/repo",
                "state_root": str(root / "state"),
                "workspace_root": str(root / "work"),
                "workflow_id": "graph",
                "base_url": "http://localhost",
            }
            with (
                patch("github_entry.github", return_value=issue),
                patch("github_entry.accepted_run", return_value=None),
                patch("github_entry.prepare_workspace", return_value=root / "work"),
                patch("github_entry.notify"),
            ):
                with self.assertRaisesRegex(ValueError, "existing platform Run"):
                    forward(config, client, 7)
        client.start_workflow.assert_not_called()

    def test_lost_start_response_recovers_original_run_without_second_clone(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        from agent_platform_client import APIError
        from github_entry import forward

        class Client:
            result = None
            starts = 0

            def workflow_by_request(self, key):
                if self.result is None:
                    raise APIError(404, "not found")
                return self.result

            def start_workflow(self, *args, **kwargs):
                self.starts += 1
                self.result = {"id": "original", "status": "running"}
                raise ConnectionError("response lost after acceptance")

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = {
                "repository": "owner/repo",
                "workspace_root": str(root / "work"),
                "state_root": str(root / "state"),
                "workflow_id": "graph",
                "base_url": "http://localhost",
            }
            issue = {
                "number": 7,
                "id": 123,
                "user": {"login": "owner"},
                "state": "open",
                "title": "original",
                "body": "task",
            }
            client = Client()
            with (
                patch("github_entry.github", return_value=issue),
                patch(
                    "github_entry.prepare_workspace",
                    return_value=root / "work" / "task",
                ) as clone,
                patch("github_entry.notify"),
            ):
                with self.assertRaises(ConnectionError):
                    forward(config, client, 7)
                issue["title"] = "edited after acceptance"
                result = forward(config, client, 7)
                self.assertEqual(result["id"], "original")
                self.assertEqual(client.starts, 1)
                self.assertEqual(clone.call_count, 1)

    def test_comment_retries_preserve_original_text_and_event_key(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        from github_entry import forward

        class Client:
            calls = []

            def workflow_by_request(self, key):
                return {"id": "run", "status": "waiting"}

            def workflow_message(self, run, message, *, request_id):
                self.calls.append((run, message, request_id))
                if len(self.calls) == 1:
                    raise ConnectionError("response lost")
                return {
                    "conversation_url": "http://localhost/conversations/c",
                    "message_id": 1,
                }

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = {
                "repository": "owner/repo",
                "workspace_root": str(root / "work"),
                "state_root": str(root / "state"),
                "workflow_id": "graph",
                "base_url": "http://localhost",
            }
            issue = {"number": 7, "id": 123, "user": {"login": "owner"}}
            comment = {
                "id": 11,
                "issue_url": "https://api.github.com/repos/owner/repo/issues/7",
                "user": {"login": "owner", "type": "User"},
                "body": "original feedback",
            }
            client = Client()

            def remote(path):
                return comment if "comments/" in path else issue

            with (
                patch("github_entry.github", side_effect=remote),
                patch("github_entry.notify"),
            ):
                with self.assertRaises(ConnectionError):
                    forward(config, client, 7, 11)
                comment["body"] = "edited feedback"
                forward(config, client, 7, 11)
                self.assertEqual(client.calls[0], client.calls[1])
                self.assertEqual(
                    client.calls[0],
                    ("run", "original feedback", "github:owner/repo:comment:11"),
                )

    def test_rejected_comment_uses_fresh_run_state_without_replaying(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import Mock, patch

        from github_entry import APIError, forward

        cases = [
            ({"status": "completed"}, "新 Issue", "再在 Actions"),
            ({"status": "stopped"}, "继续/回退", "新 Issue"),
            ({"status": "running"}, "等待交接", "不能继续或回退"),
            (ConnectionError("unavailable"), "状态未确认", "继续/回退"),
        ]
        for fresh, expected, forbidden in cases:
            with self.subTest(fresh=fresh), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                config = {
                    "repository": "owner/repo",
                    "workspace_root": str(root / "work"),
                    "state_root": str(root / "state"),
                    "base_url": "http://localhost",
                }
                issue = {"number": 7, "id": 123, "user": {"login": "owner"}}
                comment = {
                    "issue_url": "https://api.github.com/repos/owner/repo/issues/7",
                    "user": {"login": "owner", "type": "User"},
                    "body": "follow-up",
                }
                client = Mock()
                client.workflow_by_request.return_value = {
                    "id": "run",
                    "status": "running",
                }
                rejection = APIError(409, "input closed")
                client.workflow_message.side_effect = rejection
                if isinstance(fresh, Exception):
                    client.workflow_run.side_effect = fresh
                else:
                    client.workflow_run.return_value = {"id": "run", **fresh}
                with (
                    patch(
                        "github_entry.github",
                        side_effect=lambda path: (
                            comment if "comments/" in path else issue
                        ),
                    ),
                    patch("github_entry.notify") as notice,
                ):
                    with self.assertRaises(APIError) as caught:
                        forward(config, client, 7, 11)
                    self.assertIs(caught.exception, rejection)
                    client.workflow_run.assert_called_once_with("run")
                    client.workflow_message.assert_called_once_with(
                        "run", "follow-up", request_id="github:owner/repo:comment:11"
                    )
                    client.start_workflow.assert_not_called()
                    message = notice.call_args.args[3]
                    self.assertIn(expected, message)
                    self.assertNotIn(forbidden, message)
                    self.assertIn("/workflow-runs/run", message)
                    self.assertTrue((root / "state/comment-11.json").exists())
                    self.assertFalse((root / "state/comment-11-receipt.json").exists())


class MaterialEntryTest(unittest.TestCase):
    def test_explicit_material_is_checked_and_old_issues_are_compatible(self):
        import json

        from github_entry import issue_parameters

        descriptor = {
            "url": "https://api.github.com/repos/owner/repo/releases/assets/123",
            "sha256": "a" * 64,
            "version": "v1",
        }
        issue = {
            "number": 7,
            "body": "Requirements\n```agent-platform-material\n"
            + json.dumps(descriptor)
            + "\n```",
        }
        params = issue_parameters(issue, "owner/repo")
        self.assertEqual(json.loads(params["material"]), descriptor)
        self.assertEqual(params["issue_number"], "7")
        self.assertEqual(
            issue_parameters({"number": 7, "body": "ordinary task"}, "owner/repo"),
            {"issue_number": "7"},
        )
        for body in [
            issue["body"] + "\n" + issue["body"],
            "```agent-platform-material\n{}",
            "```agent-platform-material\n{}\n```",
        ]:
            with self.subTest(body=body), self.assertRaises(ValueError):
                issue_parameters({"number": 7, "body": body}, "owner/repo")

    def test_issue_form_freezes_explicit_test_scope(self):
        from github_entry import issue_parameters

        for label, value in (("快速", "quick"), ("全量", "full")):
            issue = {
                "number": 7,
                "body": "### 测试范围\r\n\r\n" + label + "\r\n\r\n### 备注\r\n正常",
            }
            self.assertEqual(issue_parameters(issue, "owner/repo")["test_scope"], value)
        for body in (
            "### 测试范围\n\n中等",
            "### 测试范围\n\n快速\n\n### 测试范围\n\n全量",
        ):
            with self.assertRaises(ValueError):
                issue_parameters({"number": 7, "body": body}, "owner/repo")

    def test_issue_form_freezes_delivery_confirmation(self):
        from github_entry import issue_parameters

        for label, value in (("人工确认", "manual"), ("自动继续", "automatic")):
            issue = {
                "number": 7,
                "body": f"### 交付确认\r\n\r\n{label}\r\n\r\n### 备注\r\n内容",
            }
            self.assertEqual(
                issue_parameters(issue, "owner/repo")["delivery_confirmation"], value
            )
        self.assertNotIn(
            "delivery_confirmation", issue_parameters({"number": 7}, "owner/repo")
        )
        for body in (
            "### 交付确认\n\n未知",
            "### 交付确认\n自动继续\n### 交付确认\n人工确认",
        ):
            with self.subTest(body=body), self.assertRaises(ValueError):
                issue_parameters({"number": 7, "body": body}, "owner/repo")

    def test_lost_response_freezes_material_with_original_issue(self):
        import json
        import tempfile
        from pathlib import Path
        from unittest.mock import Mock, patch

        from github_entry import APIError, forward

        descriptor = {
            "url": "https://api.github.com/repos/owner/repo/releases/assets/123",
            "sha256": "a" * 64,
            "version": "v1",
        }
        issue = {
            "number": 7,
            "id": 123,
            "title": "task",
            "body": "```agent-platform-material\n" + json.dumps(descriptor) + "\n```",
            "user": {"login": "owner"},
            "state": "open",
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            client = Mock()
            client.workflow_by_request.side_effect = APIError(404, "missing")
            client.start_workflow.side_effect = ConnectionError("lost response")
            config = {
                "repository": "owner/repo",
                "workflow_id": "graph",
                "state_root": str(root / "state"),
                "workspace_root": str(root / "work"),
                "base_url": "http://localhost",
            }
            with (
                patch("github_entry.github", return_value=issue),
                patch("github_entry.notify"),
                patch(
                    "github_entry.prepare_workspace",
                    return_value=root / "work" / "task",
                ),
            ):
                with self.assertRaises(ConnectionError):
                    forward(config, client, 7)
                original = client.start_workflow.call_args
                issue["body"] = "Edited without attachment"
                with self.assertRaises(ConnectionError):
                    forward(config, client, 7)
                self.assertEqual(original, client.start_workflow.call_args)
                self.assertEqual(
                    json.loads(original.kwargs["parameters"]["material"]), descriptor
                )

    def test_prune_workspaces_strips_caches_and_protects_active_dirty_unpushed(self):
        import subprocess
        from datetime import datetime, timezone

        from github_entry import prune_workspaces

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            origin = root / "origin.git"
            subprocess.run(
                ["git", "init", "--bare", "--quiet", str(origin)], check=True
            )
            seed = root / "seed"
            subprocess.run(
                ["git", "clone", "--quiet", str(origin), str(seed)], check=True
            )
            subprocess.run(
                ["git", "-C", str(seed), "config", "user.email", "t@e.invalid"],
                check=True,
            )
            subprocess.run(
                ["git", "-C", str(seed), "config", "user.name", "Test"], check=True
            )
            (seed / ".gitignore").write_text("node_modules/\nbin/\ntest-results/\n")
            (seed / "app.txt").write_text("v1\n")
            subprocess.run(
                ["git", "-C", str(seed), "add", ".gitignore", "app.txt"], check=True
            )
            subprocess.run(
                ["git", "-C", str(seed), "commit", "-q", "-m", "init"], check=True
            )
            subprocess.run(
                ["git", "-C", str(seed), "push", "--quiet", "origin", "HEAD:main"],
                check=True,
            )

            work = root / "workspaces"
            work.mkdir()

            def make_ws(name, *, dirty=False, unpushed=False):
                ws = work / name
                subprocess.run(
                    [
                        "git",
                        "clone",
                        "--quiet",
                        "--branch",
                        "main",
                        str(origin),
                        str(ws),
                    ],
                    check=True,
                )
                subprocess.run(
                    ["git", "-C", str(ws), "config", "user.email", "t@e.invalid"],
                    check=True,
                )
                subprocess.run(
                    ["git", "-C", str(ws), "config", "user.name", "Test"], check=True
                )
                (ws / "node_modules/pkg").mkdir(parents=True)
                (ws / "node_modules/pkg/a.js").write_text("x" * 2048)
                (ws / "bin").mkdir()
                (ws / "bin/app").write_bytes(b"bin" * 256)
                (ws / "test-results/qa/gocache").mkdir(parents=True)
                (ws / "test-results/qa/gocache/obj").write_bytes(b"o" * 1024)
                (ws / "test-results/qa/report.log").write_text("keep-me")
                if unpushed:
                    (ws / "app.txt").write_text("unpushed\n")
                    subprocess.run(
                        ["git", "-C", str(ws), "commit", "-aq", "-m", "local"],
                        check=True,
                    )
                if dirty:
                    (ws / "app.txt").write_text("dirty\n")
                return ws

            ws_newest = make_ws("github-issue-1")
            ws_old_clean = make_ws("github-issue-2")
            ws_old_dirty = make_ws("github-issue-3", dirty=True)
            ws_old_unpushed = make_ws("github-issue-4", unpushed=True)
            ws_old_published = make_ws("github-issue-7", unpushed=True)
            (ws_old_published / "workflow-output/r7").mkdir(parents=True)
            (ws_old_published / "workflow-output/r7/cmd.log").write_text("log")
            published_head = subprocess.check_output(
                ["git", "-C", str(ws_old_published), "rev-parse", "HEAD"], text=True
            ).strip()
            ws_running = make_ws("github-issue-5")
            ws_untracked = make_ws("github-issue-6")

            runs = [
                {
                    "id": "r1",
                    "status": "completed",
                    "workspace_path": str(ws_newest),
                    "updated_at": "2026-12-20T00:00:00Z",
                },
                {
                    "id": "r2",
                    "status": "completed",
                    "workspace_path": str(ws_old_clean),
                    "updated_at": "2026-12-01T00:00:00Z",
                },
                {
                    "id": "r3",
                    "status": "completed",
                    "workspace_path": str(ws_old_dirty),
                    "updated_at": "2026-12-02T00:00:00Z",
                },
                {
                    "id": "r4",
                    "status": "failed",
                    "workspace_path": str(ws_old_unpushed),
                    "updated_at": "2026-12-03T00:00:00Z",
                },
                {
                    "id": "r7",
                    "status": "completed",
                    "workspace_path": str(ws_old_published),
                    "updated_at": "2026-12-04T00:00:00Z",
                },
                {
                    "id": "r5",
                    "status": "running",
                    "workspace_path": str(ws_running),
                    "updated_at": "2026-12-01T00:00:00Z",
                },
            ]

            class FakeClient:
                def workflow_runs(self, *, workflow_id="", before=""):
                    return runs if not before else []

                def workflow_run(self, run_id):
                    if run_id == "r7":
                        return {
                            "id": "r7",
                            "steps": [
                                {
                                    "node_id": "publish",
                                    "connector_receipt": {
                                        "exit_code": 0,
                                        "output": json.dumps(
                                            {"head": published_head, "pushed": True}
                                        ),
                                    },
                                }
                            ],
                        }
                    return {"id": run_id, "steps": []}

            config = {"workspace_root": str(work)}
            now = datetime(2026, 12, 24, tzinfo=timezone.utc)

            # Dry run makes no mutations.
            dry = prune_workspaces(
                config,
                FakeClient(),
                keep_latest=1,
                older_than_days=7,
                dry_run=True,
                now=now,
            )
            self.assertEqual(
                sorted(x["workspace"] for x in dry["pruned"]),
                ["github-issue-2", "github-issue-7"],
            )
            self.assertTrue(ws_old_clean.exists())
            self.assertTrue(ws_old_published.exists())
            self.assertTrue((ws_newest / "node_modules").exists())

            # Real run: keeps newest (strips its caches while preserving qa log),
            # prunes old clean and published-with-workflow-output, skips dirty/unpushed/running/untracked.
            report = prune_workspaces(
                config,
                FakeClient(),
                keep_latest=1,
                older_than_days=7,
                dry_run=False,
                now=now,
            )
            self.assertEqual(
                sorted(x["workspace"] for x in report["pruned"]),
                ["github-issue-2", "github-issue-7"],
            )
            self.assertFalse(ws_old_clean.exists())
            self.assertFalse(ws_old_published.exists())
            self.assertTrue(ws_newest.exists())
            self.assertFalse((ws_newest / "node_modules").exists())
            self.assertFalse((ws_newest / "bin").exists())
            self.assertFalse((ws_newest / "test-results/qa/gocache").exists())
            self.assertEqual(
                (ws_newest / "test-results/qa/report.log").read_text(), "keep-me"
            )
            self.assertTrue(ws_old_dirty.exists())
            self.assertTrue(ws_old_unpushed.exists())
            self.assertTrue((ws_running / "node_modules").exists())
            self.assertTrue((ws_untracked / "node_modules").exists())
            reasons = {x["workspace"]: x["reason"] for x in report["skipped"]}
            self.assertEqual(reasons["github-issue-3"], "dirty_git")
            self.assertEqual(reasons["github-issue-4"], "unpushed_commits")
            self.assertEqual(reasons["github-issue-5"], "non_terminal_run")
            self.assertEqual(reasons["github-issue-6"], "untracked_by_platform")


if __name__ == "__main__":
    unittest.main()
