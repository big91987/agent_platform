"""Read step, tool and regression timings from a finished development workflow."""

import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path


def instant(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def milliseconds(start, end):
    return round((end - start).total_seconds() * 1000)


def events(client, conversation):
    after = 0
    while page := client.events(conversation, after=after):
        for event in page:
            if event["id"] <= after:
                raise ValueError("Conversation event cursor did not advance")
            after = event["id"]
            yield event


def browser_exit(result):
    if isinstance(result, list) and result and isinstance(result[0], dict):
        result = result[0].get("text")
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except ValueError:
            return None
    if isinstance(result, dict) and type(result.get("exit_code")) is int:
        return result["exit_code"]


def agent_times(records, start, end):
    pending, intervals, browser, api = {}, [], [], []
    for event in records:
        raw = event.get("raw") or {}
        item = raw.get("item") or {}
        key = item.get("id")
        kind = event["type"]
        if kind == "claude.result":
            api.append((raw.get("native") or {}).get("duration_api_ms"))
        elif kind == "item.started" and key and item.get("tool"):
            scope = None
            if item["tool"].endswith("-development-browser__run"):
                args = item.get("arguments", {})
                name = args.get("scope", "default") if isinstance(args, dict) else None
                scope = (
                    name
                    if isinstance(name, str)
                    and re.fullmatch(r"[a-zA-Z0-9_-]{1,40}", name)
                    else "?"
                )
            pending[key] = (instant(event["created_at"]), scope)
        elif kind == "item.completed" and key in pending:
            at, scope = pending.pop(key)
            left, right = max(start, at), min(end, instant(event["created_at"]))
            if right < left:
                continue
            intervals.append((left, right))
            if scope:
                browser.append(
                    dict(
                        scope=scope,
                        elapsed_ms=milliseconds(left, right),
                        exit_code=browser_exit(item.get("result")),
                    )
                )
    # A synchronous tool can overlap other calls. Count the occupied interval once.
    cursor, seconds = start, 0
    for left, right in sorted(intervals):
        seconds += max(0, (right - max(cursor, left)).total_seconds())
        cursor = max(cursor, right)
    # Continuations may return cumulative provider timings.
    duration = api[0] if len(api) == 1 else None
    if type(duration) is not int or not 0 <= duration <= milliseconds(start, end):
        duration = None
    return dict(
        tool_calls=len(intervals),
        unfinished_calls=len(pending),
        tools_ms=round(seconds * 1000),
        browser=browser,
        result_count=len(api),
        api_ms=duration,
    )


def regression_times(receipt):
    # Command previews retain the beginning and end. Missing fields on older
    # versions or incomplete receipts are unknown, not zero.
    lines = (receipt.get("output") or "").strip().splitlines()
    if not lines:
        return {}
    try:
        header = json.loads(lines[0])
    except ValueError:
        return {}
    if not isinstance(header, dict) or header.get("mode") not in ("executed", "reused"):
        return {}
    result = {"mode": header["mode"]}
    for key in ("preflight_ms", "fingerprint_ms"):
        if type(header.get(key)) is int and header[key] >= 0:
            result[key] = header[key]
    if header["mode"] == "reused":
        if type(header.get("original_seq")) is int:
            result["original_seq"] = header["original_seq"]
    elif not (receipt.get("log") or {}).get("truncated"):
        try:
            footer = json.loads(lines[-1])
        except ValueError:
            return result
        timing = footer.get("fixed_test_timing") if isinstance(footer, dict) else None
        for key in ("command_ms", "recheck_ms"):
            if (
                isinstance(timing, dict)
                and type(timing.get(key)) is int
                and timing[key] >= 0
            ):
                result[key] = timing[key]
    return result


def measure(client, run_id):
    run = client.workflow_run(run_id)
    if run["status"] not in ("completed", "failed", "stopped"):
        raise ValueError("Run is not finished")
    rows = []
    for step in run["steps"]:
        start, end = instant(step["created_at"]), instant(step["updated_at"])
        row = dict(
            seq=step["seq"],
            node=step["node_id"],
            status=step["status"],
            elapsed_ms=milliseconds(start, end),
        )
        route = (step.get("result") or {}).get("route")
        if route in ("next", "failed"):
            row["route"] = route
        if step.get("conversation_id"):
            row.update(agent_times(events(client, step["conversation_id"]), start, end))
        receipt = step.get("connector_receipt") or {}
        if type(receipt.get("exit_code")) is int:
            row["exit_code"] = receipt["exit_code"]
        if step["node_id"] == "tests":
            row.update(regression_times(receipt))
        rows.append(row)
    return dict(run=run_id, status=run["status"], steps=rows)


def main():
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "sdk/python"))
    from agent_platform_client import APIError, Client

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--platform-url", required=True)
    parser.add_argument("--token-file", type=Path, required=True)
    parser.add_argument("run_id")
    args = parser.parse_args()
    try:
        client = Client(args.platform_url, args.token_file.read_text().strip())
        data = measure(client, args.run_id)
    except APIError as exc:
        parser.error(f"Cannot read Run or events (HTTP {exc.status_code})")
    except (OSError, ValueError):
        parser.error("Check the connection, token file and completed Run history")
    print(json.dumps(data, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
