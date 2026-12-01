import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class DevelopmentBrowserTest(unittest.TestCase):
    def test_only_configured_scope_runs_and_child_excludes_model_credentials(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            command = [sys.executable, "-c", (
                "import os; assert 'ANTHROPIC_AUTH_TOKEN' not in os.environ; print('verified')"
            )]
            calls = [
                {"id": 1, "method": "tools/call", "params": {
                    "name": "run", "arguments": {"scope": "other", "argv": ["echo"]},
                }},
                {"id": 2, "method": "tools/call", "params": {
                    "name": "run", "arguments": {"scope": "390"},
                }},
            ]
            stdout = subprocess.check_output([
                sys.executable, str(Path(__file__).with_name("development_browser.py")),
                "--workspace-root", str(root), "--command-json", json.dumps({"default": command, "390": command}),
                "--timeout", "2",
            ], cwd=root, env={**os.environ, "ANTHROPIC_AUTH_TOKEN": "fixture-only"},
                input="\n".join(json.dumps(call) for call in calls), text=True)
            rejected, valid = [json.loads(row)["result"] for row in stdout.splitlines()]
            self.assertTrue(rejected["isError"])
            self.assertFalse(valid["isError"])
            self.assertEqual(json.loads(valid["content"][0]["text"])["output_tail"], "verified\n")
