import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import chdir
from pathlib import Path
from unittest.mock import patch


class DevelopmentBrowserTest(unittest.TestCase):
    def test_described_scopes_explain_coverage_without_exposing_commands(self):
        from install import browser_commands

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            configured = browser_commands(
                json.dumps(
                    {
                        "default": [sys.executable, "-c", "raise SystemExit(4)"],
                        "page": {
                            "description": "当前页的交互与截图",
                            "command": [
                                sys.executable,
                                "-c",
                                "print('page checked')",
                                "private-build-arg",
                            ],
                        },
                    }
                )
            )
            calls = [
                {"id": 1, "method": "tools/list"},
                {
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "run",
                        "arguments": {"scope": "page"},
                    },
                },
                {
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "run", "arguments": {}},
                },
            ]
            stdout = subprocess.check_output(
                [
                    sys.executable,
                    str(Path(__file__).with_name("development_browser.py")),
                    "--workspace-root",
                    str(root),
                    "--command-json",
                    json.dumps(configured),
                    "--timeout",
                    "2",
                ],
                cwd=root,
                input="\n".join(json.dumps(call) for call in calls),
                text=True,
            )
            listing, result, fallback = [
                json.loads(row)["result"] for row in stdout.splitlines()
            ]
            scope = listing["tools"][0]["inputSchema"]["properties"]["scope"]
            self.assertIn("当前页的交互与截图", scope["description"])
            self.assertNotIn("private-build-arg", json.dumps(listing))
            self.assertEqual(
                json.loads(result["content"][0]["text"])["output_tail"],
                "page checked\n",
            )
            self.assertEqual(json.loads(fallback["content"][0]["text"])["exit_code"], 4)

    def test_only_configured_scope_runs_and_child_excludes_model_credentials(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            command = [
                sys.executable,
                "-c",
                (
                    "import os; assert 'ANTHROPIC_AUTH_TOKEN' not in os.environ; print('verified')"
                ),
            ]
            calls = [
                {
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "run",
                        "arguments": {"scope": "other", "argv": ["echo"]},
                    },
                },
                {
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "run",
                        "arguments": {"scope": "390"},
                    },
                },
                {
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "run", "arguments": {}},
                },
            ]
            stdout = subprocess.check_output(
                [
                    sys.executable,
                    str(Path(__file__).with_name("development_browser.py")),
                    "--workspace-root",
                    str(root),
                    "--command-json",
                    json.dumps(
                        {
                            "default": [sys.executable, "-c", "raise SystemExit(7)"],
                            "390": command,
                        }
                    ),
                    "--timeout",
                    "2",
                ],
                cwd=root,
                env={**os.environ, "ANTHROPIC_AUTH_TOKEN": "fixture-only"},
                input="\n".join(json.dumps(call) for call in calls),
                text=True,
            )
            rejected, valid, failed = [
                json.loads(row)["result"] for row in stdout.splitlines()
            ]
            self.assertTrue(rejected["isError"])
            self.assertFalse(valid["isError"])
            self.assertTrue(failed["isError"])
            failure = json.loads(failed["content"][0]["text"])
            self.assertEqual((failure["scope"], failure["exit_code"]), ("default", 7))
            self.assertGreaterEqual(failure["elapsed_ms"], 0)
            receipt = json.loads(valid["content"][0]["text"])
            self.assertEqual(receipt["output_tail"], "verified\n")
            self.assertEqual(receipt["scope"], "390")
            self.assertGreaterEqual(receipt["elapsed_ms"], 0)


class BrowserRuntimeTest(unittest.TestCase):
    def test_frozen_runtime_anchor_selects_and_prepares_the_updated_project_lock(self):
        from browser_runtime import prepare_workspace, provision_runtime
        from development_browser import run_browser

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            workspace, runtimes = root / "task", root / "installed"
            workspace.mkdir()
            (workspace / "package.json").write_text("{}")

            def install(lock):
                (workspace / "package-lock.json").write_text(lock)
                browser_cache = root / ("browser-" + lock)
                (browser_cache / "chromium_headless_shell-test").mkdir(parents=True)
                with patch.dict(
                    os.environ, {"PLAYWRIGHT_BROWSERS_PATH": str(browser_cache)}
                ):
                    with patch("browser_runtime.subprocess.run"):
                        version = provision_runtime(workspace, runtimes)
                cli = version / "node_modules/playwright/cli.js"
                cli.parent.mkdir(parents=True)
                cli.write_text(lock)
                return version

            anchor = install("first")
            prepare_workspace(workspace, anchor)
            upgraded = install("next")
            (workspace / "package.json").write_text(
                json.dumps({"scripts": {"test": "make verify"}})
            )
            self.assertEqual(prepare_workspace(workspace, anchor), upgraded)

            package = workspace / "node_modules/playwright/cli.js"
            self.assertEqual(package.read_text(), "next")
            self.assertEqual(
                (anchor / "node_modules/playwright/cli.js").read_text(), "first"
            )
            self.assertNotEqual(anchor, upgraded)
            with chdir(workspace):
                result = run_browser(
                    root,
                    [
                        sys.executable,
                        "-c",
                        "import os; print(os.environ['PLAYWRIGHT_BROWSERS_PATH'])",
                    ],
                    2,
                    anchor,
                )
            self.assertEqual(result["exit_code"], 0)
            self.assertEqual(result["output_tail"].strip(), str(root / "browser-next"))

            (workspace / "package.json").write_text(
                json.dumps({"devDependencies": {"playwright": "2.0"}})
            )
            with self.assertRaisesRegex(ValueError, "dependencies changed"):
                prepare_workspace(workspace, anchor)
            self.assertEqual(package.read_text(), "next")

    def test_task_preparation_restores_managed_dependencies_after_npm_ci(self):
        from browser_runtime import prepare_workspace, project_packages, runtime_version

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            workspace, runtimes = root / "task", root / "installed"
            workspace.mkdir()
            subprocess.run(["git", "init", "--quiet", str(workspace)], check=True)
            (workspace / ".gitignore").write_text("node_modules/\n")
            (workspace / "package.json").write_text("{}")

            def register(lock):
                (workspace / "package-lock.json").write_text(lock)
                packages = project_packages(workspace)
                runtime = runtimes / runtime_version(packages)
                cli = runtime / "node_modules/playwright/cli.js"
                cli.parent.mkdir(parents=True)
                cli.write_text(lock)
                browser = root / "cache"
                (browser / "chromium_headless_shell-test").mkdir(
                    parents=True, exist_ok=True
                )
                (runtime / "browsers-path").write_text(str(browser))
                for name, contents in packages.items():
                    (runtime / name).write_bytes(contents)
                return runtime

            original = register("first")
            modules = workspace / "node_modules"
            modules.mkdir()
            npm_lock = modules / ".package-lock.json"
            npm_lock.write_text("{}")
            with self.assertRaisesRegex(
                ValueError, "different browser dependency installation"
            ):
                prepare_workspace(workspace, original)
            self.assertTrue(npm_lock.is_file())
            npm_lock.unlink()
            modules.rmdir()
            self.assertEqual(prepare_workspace(workspace, original), original)

            (modules / ".agent-platform-browser-runtime").unlink()
            npm_lock.write_text("{}")
            updated = register("next")
            tracked = modules / "tracked.js"
            tracked.write_text("project file")
            subprocess.run(
                ["git", "add", "--force", "node_modules/tracked.js"],
                cwd=workspace,
                check=True,
            )
            with self.assertRaisesRegex(
                ValueError, "different browser dependency installation"
            ):
                prepare_workspace(workspace, original)
            self.assertEqual(tracked.read_text(), "project file")
            subprocess.run(
                ["git", "rm", "--cached", "--force", "node_modules/tracked.js"],
                cwd=workspace,
                stdout=subprocess.DEVNULL,
                check=True,
            )
            tracked.unlink()
            self.assertEqual(prepare_workspace(workspace, original), updated)
            self.assertEqual((modules / "playwright/cli.js").read_text(), "next")
            self.assertEqual(
                (original / "node_modules/playwright/cli.js").read_text(), "first"
            )

    def test_upgrade_repairs_evicted_browser_using_recorded_cache(self):
        from browser_runtime import provision_runtime

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project, destination, cache = (
                root / "project",
                root / "installed",
                root / "browser-cache",
            )
            project.mkdir()
            for name in ("package.json", "package-lock.json"):
                (project / name).write_text(name)
            with patch.dict(os.environ, {"PLAYWRIGHT_BROWSERS_PATH": str(cache)}):
                with patch("browser_runtime.subprocess.run") as process:
                    runtime = provision_runtime(project, destination)
                    self.assertEqual(len(process.call_args_list), 3)
                    npm = process.call_args_list[0].args[0]
                    self.assertIn("--ignore-scripts", npm)
                    self.assertIn("--include=optional", npm)
            cli = runtime / "node_modules/playwright/cli.js"
            cli.parent.mkdir(parents=True)
            cli.write_text("installed")
            self.assertFalse(cache.exists())

            with patch("browser_runtime.subprocess.run") as process:
                self.assertEqual(provision_runtime(project, destination), runtime)
                install, smoke = process.call_args_list
                self.assertEqual(
                    install.args[0],
                    [
                        "node",
                        "node_modules/playwright/cli.js",
                        "install",
                        "chromium",
                    ],
                )
                self.assertNotIn("timeout", install.kwargs)
                self.assertEqual(
                    install.kwargs["env"]["PLAYWRIGHT_BROWSERS_PATH"], str(cache)
                )
                self.assertEqual(smoke.args[0][:2], ["node", "-e"])

    def test_task_preparation_copies_locked_dependencies_without_running_an_installer(
        self,
    ):
        from browser_runtime import prepare_workspace

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runtime, workspace = root / "prepared", root / "run"
            cli = runtime / "node_modules/playwright/cli.js"
            cli.parent.mkdir(parents=True)
            cli.write_text("prepared copy")
            (runtime / "browsers/chromium_headless_shell-test").mkdir(parents=True)
            (runtime / "browsers-path").write_text(str(runtime / "browsers"))
            workspace.mkdir()
            for name in ("package.json", "package-lock.json"):
                (runtime / name).write_text(name)
                (workspace / name).write_text(name)

            prepare_workspace(workspace, runtime)
            prepare_workspace(workspace, runtime)
            installed = workspace / "node_modules/playwright/cli.js"
            self.assertEqual(installed.read_text(), "prepared copy")
            installed.write_text("changed in this task")
            self.assertEqual(cli.read_text(), "prepared copy")

            (workspace / "package-lock.json").write_text("another lock")
            with self.assertRaisesRegex(ValueError, "dependencies changed"):
                prepare_workspace(workspace, runtime)

    def test_copy_node_modules_falls_back_cleanly_when_cow_clone_unavailable(self):
        from browser_runtime import copy_node_modules

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            src = root / "src"
            dst = root / "dst"
            (src / "pkg").mkdir(parents=True)
            (src / "pkg/index.js").write_text("module.exports = 1;")
            (src / "link").symlink_to("pkg/index.js")

            with patch(
                "browser_runtime.subprocess.run",
                return_value=subprocess.CompletedProcess(["cp"], 1),
            ):
                copy_node_modules(src, dst)

            self.assertEqual((dst / "pkg/index.js").read_text(), "module.exports = 1;")
            self.assertTrue((dst / "link").is_symlink())
            (dst / "pkg/index.js").write_text("changed")
            self.assertEqual((src / "pkg/index.js").read_text(), "module.exports = 1;")
