"""Run the project's configured browser checks as a tool in the current Agent session."""

import argparse
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def project_environment():
    return {
        k: v
        for k, v in os.environ.items()
        if k
        in {
            "PATH",
            "HOME",
            "USER",
            "TMPDIR",
            "LANG",
            "PLAYWRIGHT_BROWSERS_PATH",
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "NO_PROXY",
            "GOCACHE",
        }
    }


def run_browser(root, command, timeout, runtime=None):
    workspace = Path.cwd().resolve()
    if not workspace.is_relative_to(root.resolve(strict=True)):
        raise ValueError("The task workspace is outside the configured root")
    environment = project_environment()
    if runtime:
        from browser_runtime import runtime_environment, workspace_runtime

        environment = runtime_environment(workspace_runtime(workspace, runtime))
    with tempfile.TemporaryFile() as output:
        process = subprocess.Popen(
            command,
            cwd=workspace,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            code = process.wait(timeout=timeout)
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
        size = output.tell()
        output.seek(max(0, size - 12_000))
        return {
            "exit_code": code,
            "output_tail": output.read().decode(errors="replace"),
            "output_truncated": size > 12_000,
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace-root", required=True, type=Path)
    parser.add_argument("--command-json", required=True)
    parser.add_argument("--timeout", type=int, required=True)
    parser.add_argument("--browser-runtime", type=Path)
    args = parser.parse_args()
    from install import browser_commands, browser_scope_guide

    commands = browser_commands(args.command_json)

    def stop(signum, _):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGHUP, stop)
    for line in sys.stdin:
        request = json.loads(line)
        if "id" not in request:
            continue
        method = request.get("method")
        params = request.get("params", {})
        error = None
        if method == "initialize":
            result = {
                "protocolVersion": params["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "development-browser", "version": "1"},
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {
                "tools": [
                    {
                        "name": "run",
                        "description": (
                            "Run the smallest configured project journey that checks the current acceptance criteria. "
                            "Leave shared suites to the fixed regression step. Use a broader scope only for a specific "
                            "failed check or a gap in targeted coverage."
                        ),
                        "inputSchema": {
                            "type": "object",
                            "additionalProperties": False,
                            "properties": {
                                "scope": {
                                    "type": "string",
                                    "enum": list(commands),
                                    "description": browser_scope_guide(commands),
                                }
                            },
                        },
                    }
                ]
            }
        elif method == "tools/call" and params.get("name") == "run":
            arguments = params.get("arguments", {})
            scope = (
                arguments.get("scope", "default")
                if isinstance(arguments, dict)
                else None
            )
            if (
                not isinstance(scope, str)
                or scope not in commands
                or set(arguments) - {"scope"}
            ):
                result, code = {"error": "Use one configured browser test scope"}, 1
            else:
                started = time.monotonic_ns()
                try:
                    entry = commands[scope]
                    command = entry["command"] if isinstance(entry, dict) else entry
                    result = run_browser(
                        args.workspace_root, command, args.timeout, args.browser_runtime
                    )
                    code = result["exit_code"]
                except subprocess.TimeoutExpired:
                    result, code = {"error": "Browser checks timed out"}, 1
                except (OSError, ValueError) as exc:
                    result, code = {"error": str(exc)}, 1
                result.update(
                    scope=scope, elapsed_ms=(time.monotonic_ns() - started) // 1_000_000
                )
            result = {
                "content": [{"type": "text", "text": json.dumps(result)}],
                "isError": code != 0,
            }
        else:
            error = {"code": -32601, "message": "Unsupported tool method or input"}
        response = {"error": error} if error else {"result": result}
        print(
            json.dumps({"jsonrpc": "2.0", "id": request["id"], **response}), flush=True
        )


if __name__ == "__main__":
    main()
