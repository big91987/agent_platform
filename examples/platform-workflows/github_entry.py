#!/usr/bin/env python3
"""Trusted CI adapter: forward an Issue event, never schedule development stages."""

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path

from agent_platform_client import APIError, Client
from materials import validate_description

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "github"))
from requirements import github  # noqa: E402


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as output:
        json.dump(value, output, ensure_ascii=False, indent=2)
        temporary = Path(output.name)
    temporary.chmod(0o600)
    temporary.replace(path)


def issue_parameters(issue, repository):
    body = issue.get("body") or ""
    opened = re.findall(r"^ {0,3}```agent-platform-material[^\n]*$", body, re.MULTILINE)
    blocks = re.findall(
        r"^ {0,3}```agent-platform-material\r?\n(.*?)\r?\n {0,3}```[ \t]*$",
        body,
        re.MULTILINE | re.DOTALL,
    )
    parameters = {"issue_number": str(issue["number"])}
    scopes = re.findall(
        r"^### 测试范围[ \t]*\r?\n(.*?)(?=^#{1,6} |\Z)", body, re.MULTILINE | re.DOTALL
    )
    if scopes:
        scope = {"快速": "quick", "全量": "full"}.get(scopes[0].strip())
        if len(scopes) != 1 or scope is None:
            raise ValueError("Choose exactly one test scope: 快速 or 全量")
        parameters["test_scope"] = scope
    confirmation = re.findall(
        r"^### 交付确认[ \t]*\r?\n(.*?)(?=^#{1,6} |\Z)",
        body,
        re.MULTILINE | re.DOTALL,
    )
    if confirmation:
        choice = {"人工确认": "manual", "自动继续": "automatic"}.get(
            confirmation[0].strip()
        )
        if len(confirmation) != 1 or choice is None:
            raise ValueError(
                "Choose exactly one delivery confirmation: 人工确认 or 自动继续"
            )
        parameters["delivery_confirmation"] = choice
    if opened:
        if len(opened) != 1 or len(blocks) != 1:
            raise ValueError("Issue must contain exactly one complete material block")
        description = validate_description(blocks[0], repository)
        parameters["material"] = json.dumps(
            description, sort_keys=True, separators=(",", ":")
        )
    return parameters


def platform_output(body):
    return any(
        marker in (body or "")
        for marker in ("<!-- agent-platform:", "<!-- agent-platform-hook:")
    )


def event_input(config, env, event):
    repo = config["repository"]
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        raise ValueError("Invalid configured repository")
    owner = repo.split("/")[0]
    if (
        env.get("GITHUB_REPOSITORY") != repo
        or event.get("repository", {}).get("full_name") != repo
        or env.get("GITHUB_ACTOR") != owner
        or env.get("GITHUB_TRIGGERING_ACTOR") != owner
        or event.get("sender", {}).get("login") != owner
    ):
        raise ValueError("Only this repository's owner may forward events")
    kind = env.get("GITHUB_EVENT_NAME")
    if kind == "workflow_dispatch":
        inputs = event.get("inputs", {})
        number, comment = inputs.get("issue", ""), inputs.get("comment_id", "")
        if (
            not str(number).isdigit()
            or int(number) < 1
            or (comment and (not str(comment).isdigit() or int(comment) < 1))
        ):
            raise ValueError("Positive Issue/comment numbers required")
        return int(number), int(comment or 0)
    issue = event.get("issue", {})
    if (
        "pull_request" in issue
        or not isinstance(issue.get("number"), int)
        or issue["number"] < 1
    ):
        raise ValueError("A product Issue is required")
    labels = {x["name"] for x in issue.get("labels", [])}
    selected = config.get("issue_label")
    if selected != "harness-opensandbox" and "harness-opensandbox" in labels:
        return None
    if selected:
        if selected not in labels:
            return None
    elif labels.intersection(
        config.get(
            "excluded_issue_labels",
            ["harness-opensandbox", "harness-claude"]
            if config.get("issue_label") != "harness-claude"
            else ["harness-opensandbox"],
        )
    ):
        return None
    if kind == "issues" and event.get("action") in ("opened", "labeled"):
        if event.get("action") == "labeled" and (
            not selected or event.get("label", {}).get("name") != selected
        ):
            return None
        if issue.get("user", {}).get("login") != owner:
            raise ValueError("Issue author is not authorized")
        if platform_output(issue.get("body")):
            return None
        return issue["number"], 0
    if kind == "issue_comment" and event.get("action") == "created":
        comment = event["comment"]
        if (
            comment.get("user", {}).get("login") != owner
            or comment.get("user", {}).get("type") != "User"
        ):
            raise ValueError("Comment author is not authorized")
        if platform_output(comment.get("body")):
            return None
        if not isinstance(comment.get("id"), int) or comment["id"] < 1:
            raise ValueError("Invalid comment ID")
        return issue["number"], comment["id"]
    raise ValueError("Unsupported GitHub event")


def validate_proxy(config):
    proxy = config.get("git_proxy", "")
    if proxy:
        parsed = urllib.parse.urlsplit(proxy)
        if (
            parsed.scheme not in ("http", "https", "socks5", "socks5h")
            or not parsed.hostname
            or parsed.username
            or parsed.password
        ):
            raise ValueError("Git proxy must be an endpoint without credentials")


def configure_transport(config, directory):
    # Persist only a credential-free endpoint in this installation's checkout.
    validate_proxy(config)
    if "git_proxy" in config:
        subprocess.run(
            [
                "git",
                "-C",
                str(directory),
                "config",
                "--local",
                "http.proxy",
                config["git_proxy"],
            ],
            check=True,
            capture_output=True,
        )


def prepare_workspace(config, issue_id):
    validate_proxy(config)
    root = Path(config["workspace_root"]).resolve(strict=True)
    directory = root / ("github-issue-" + str(issue_id))
    remote = "https://github.com/" + config["repository"] + ".git"
    if directory.exists():
        if directory.is_symlink() or not directory.resolve().is_relative_to(root):
            raise ValueError("Issue checkout escapes configured workspace root")
        actual = subprocess.check_output(
            ["git", "-C", str(directory), "remote", "get-url", "origin"], text=True
        ).strip()
        if actual != remote:
            raise ValueError("Existing checkout belongs to another repository")
        configure_transport(config, directory)
        return directory
    base = config.get("base", "main")
    subprocess.run(
        ["git", "check-ref-format", "--branch", base], check=True, capture_output=True
    )
    state = entry_state(config)
    cache = state / "checkout.git"
    git_remote = [
        "git",
        *(
            ["-c", "http.proxy=" + config["git_proxy"]]
            if config.get("git_proxy")
            else []
        ),
        "-c",
        "credential.helper=",
        "-c",
        "credential.helper=!gh auth git-credential",
    ]
    with (state / "checkout.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if cache.is_symlink():
            raise ValueError("GitHub checkout cache must be a private repository")
        if cache.exists():
            cached_remote = subprocess.check_output(
                [
                    "git",
                    "--git-dir",
                    str(cache),
                    "config",
                    "--local",
                    "--get",
                    "remote.origin.url",
                ],
                text=True,
            ).strip()
            if cached_remote != remote:
                raise ValueError("GitHub checkout cache belongs to another repository")
            subprocess.run(
                [
                    *git_remote,
                    "--git-dir",
                    str(cache),
                    "fetch",
                    "--no-tags",
                    "origin",
                    f"+refs/heads/{base}:refs/heads/{base}",
                ],
                check=True,
                capture_output=True,
            )
        else:
            # A failed first download leaves no cache for a future Issue to reuse.
            with tempfile.TemporaryDirectory(
                prefix=".checkout-", dir=state
            ) as temporary:
                bare = Path(temporary) / "repo.git"
                subprocess.run(
                    [
                        *git_remote,
                        "clone",
                        "--bare",
                        "--single-branch",
                        "--no-tags",
                        "--branch",
                        base,
                        "--",
                        remote,
                        str(bare),
                    ],
                    check=True,
                    capture_output=True,
                )
                bare.rename(cache)
        # Copy local objects so neither the cache nor another Issue can change
        # this checkout. Keep the real origin, including for official publication.
        with tempfile.TemporaryDirectory(prefix=".issue-clone-", dir=root) as temporary:
            checkout = Path(temporary) / "checkout"
            subprocess.run(
                [
                    "git",
                    "clone",
                    "--local",
                    "--no-hardlinks",
                    "--dissociate",
                    "--single-branch",
                    "--no-tags",
                    "--branch",
                    base,
                    "--",
                    str(cache),
                    str(checkout),
                ],
                check=True,
                capture_output=True,
            )
            subprocess.run(
                ["git", "-C", str(checkout), "remote", "set-url", "origin", remote],
                check=True,
                capture_output=True,
            )
            configure_transport(config, checkout)
            checkout.rename(directory)
    return directory


def accepted_run(client, key):
    try:
        return client.workflow_by_request(key)
    except APIError as error:
        if error.status_code != 404:
            raise
        return None


def failure_diagnostic(error):
    if isinstance(error, subprocess.CalledProcessError):
        if error.cmd[:2] == ["gh", "api"]:
            stderr = error.stderr or ""
            if isinstance(stderr, bytes):
                stderr = stderr.decode(errors="replace")
            status = re.search(
                r"(?m)^gh: [^\r\n]*\(HTTP ([45][0-9]{2})\)[ \t]*$", stderr
            )
            if status:
                return f"GitHub API failed: HTTP {status[1]} (response withheld)"
            if any(
                term in stderr.lower()
                for term in (
                    "proxyconnect",
                    "connection refused",
                    "no such host",
                    "could not resolve",
                    "tls handshake",
                    "i/o timeout",
                    "connection reset",
                    "unexpected eof",
                )
            ):
                return "GitHub API failed: transport error (details withheld)"
            return "GitHub API failed: unknown cause (response withheld)"
        return f"External command failed: exit {error.returncode} (details withheld)"
    if isinstance(error, subprocess.TimeoutExpired):
        return "External command timed out (details withheld)"
    return str(error)


def report_run(config, result):
    link = f"{config['base_url']}/workflow-runs/{result['id']}"
    print(f"Run {result['id']} · {result['status']} · {link}", flush=True)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a") as output:
            output.write(f"[打开平台 Run]({link})\n")


def notify(repo, number, key, body, *, github_call=None):
    call = github_call or github
    marker = (
        "<!-- agent-platform:entry:" + hashlib.sha256(key.encode()).hexdigest() + " -->"
    )
    comments = call(
        f"repos/{repo}/issues/{number}/comments?per_page=100", paginate=True
    )
    if any(
        marker in (comment.get("body") or "")
        and comment["user"]["login"] in (repo.split("/")[0], "github-actions[bot]")
        for comment in comments
    ):
        return
    call(f"repos/{repo}/issues/{number}/comments", {"body": body + "\n\n" + marker})


def configured_github_call(config, call=None):
    validate_proxy(config)
    call = call or github
    if config.get("git_proxy"):
        # Scope GitHub transport to child calls; platform API and parent stay unchanged.
        return partial(call, env={**os.environ, "HTTPS_PROXY": config["git_proxy"]})
    return call


def entry_state(config):
    state = Path(config["state_root"]).resolve()
    workspace = Path(config["workspace_root"]).resolve()
    if state.is_relative_to(workspace) or workspace.is_relative_to(state):
        raise ValueError("Adapter state must be outside Agent workspaces")
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    return state


def forward(
    config, client, number, comment_id=0, legacy_config=None, claude_config=None
):
    github_call = configured_github_call(config)
    repo = config["repository"]
    owner = repo.split("/")[0]
    issue = github_call(f"repos/{repo}/issues/{number}")
    if {x["name"] for x in issue.get("labels", [])}.intersection(
        (
            {"harness-opensandbox", "harness-claude"}
            if config.get("issue_label") != "harness-claude"
            else {"harness-opensandbox"}
        ).union(config.get("excluded_issue_labels", []))
    ):
        raise ValueError(
            "Issue selects another Pipeline; the legacy entry must not start or forward it"
        )
    if (
        "pull_request" in issue
        or issue["number"] != number
        or issue["user"]["login"] != owner
    ):
        raise ValueError("Expected an owner-authored product Issue")
    if platform_output(issue.get("body")):
        raise ValueError(
            "This Issue is output of an existing platform Run; continue from that Run's page, "
            "or create a new Issue for new work. It cannot start a second Run."
        )
    if config.get("issue_label") and config["issue_label"] not in {
        x["name"] for x in issue.get("labels", [])
    }:
        raise ValueError("Issue does not select this Pipeline")
    is_claude = config.get("issue_label") == "harness-claude"
    owner_entry = "claude" if is_claude else "legacy"
    peer_path = legacy_config if is_claude else claude_config
    state = entry_state(config)
    peer_state = None
    retired_through_issue = None
    if peer_path:
        try:
            peer = json.loads(Path(peer_path).read_text())
        except (OSError, ValueError) as error:
            raise ValueError(
                "Cannot read the private peer entry configuration"
            ) from error
        if not isinstance(peer, dict) or peer.get("repository") != repo:
            raise ValueError(
                "Peer entry configuration does not match this repository and route"
            )
        if "retired_through_issue" in peer:
            retired_through_issue = peer["retired_through_issue"]
            if (
                not is_claude
                or set(peer) != {"repository", "retired_through_issue"}
                or type(retired_through_issue) is not int
                or retired_through_issue <= 0
            ):
                raise ValueError("Invalid retired legacy entry configuration")
            legacy = github_call(
                f"repos/{repo}/actions/workflows/agent-platform-entry.yml"
            )
            if (
                not isinstance(legacy, dict)
                or legacy.get("state") != "disabled_manually"
                or legacy.get("path") != ".github/workflows/agent-platform-entry.yml"
            ):
                raise ValueError(
                    "The legacy entry is still active or could not be verified"
                )
        else:
            if (peer.get("issue_label") == "harness-claude") == is_claude:
                raise ValueError(
                    "Peer entry configuration does not match this repository and route"
                )
            peer_state = entry_state(peer)
            if peer_state == state:
                raise ValueError("Each entry needs its own private receipt directory")
    key = f"github:{repo}:issue:{issue['id']}"
    # Always lock legacy first, including its historical per-Issue lock.
    # Keep both locks until the frozen request and its acceptance are recorded.
    roots = (peer_state, state) if is_claude else (state, peer_state)
    with ExitStack() as locks:
        for root in filter(None, roots):
            lock = locks.enter_context((root / (str(issue["id"]) + ".lock")).open("a"))
            fcntl.flock(lock, fcntl.LOCK_EX)
        claim = (roots[0] or state) / (str(issue["id"]) + "-entry.json")
        peer_receipts = ("-start.json", "-run.json")
        if peer_state and peer_state != claim.parent:
            peer_receipts += ("-entry.json",)
        if (claim.exists() and json.loads(claim.read_text()) != owner_entry) or (
            peer_state
            and any(
                (peer_state / (str(issue["id"]) + suffix)).exists()
                for suffix in peer_receipts
            )
        ):
            raise ValueError(
                "This Issue belongs to the other entry. Continue from its existing Run."
            )
        current = accepted_run(client, key)
        if (
            current
            and config.get("issue_label") == "harness-claude"
            and current.get("workflow_id") != config["workflow_id"]
        ):
            raise ValueError("Existing Issue Run belongs to a different workflow")
        if (
            retired_through_issue is not None
            and number <= retired_through_issue
            and not current
        ):
            raise ValueError(
                "This Issue predates the cutover and has no Run on this entry. "
                "Continue from its original Run if it was accepted before the legacy entry was retired."
            )
        if current and not claim.exists():
            save(claim, owner_entry)
        if comment_id:
            if not current:
                raise ValueError(
                    "Issue has no Run; start it before forwarding comments"
                )
            comment = github_call(f"repos/{repo}/issues/comments/{comment_id}")
            if (
                comment.get("issue_url")
                != f"https://api.github.com/repos/{repo}/issues/{number}"
                or comment["user"]["login"] != owner
                or comment["user"].get("type") != "User"
            ):
                raise ValueError("Comment does not belong to this authorized Issue")
            if platform_output(comment.get("body")):
                return current
            event_key = f"github:{repo}:comment:{comment_id}"
            snapshot = state / ("comment-" + str(comment_id) + ".json")
            payload = {"message": comment.get("body") or "", "run_id": current["id"]}
            if snapshot.exists():
                payload = json.loads(snapshot.read_text())
            else:
                save(snapshot, payload)
            if payload["run_id"] != current["id"]:
                raise ValueError("Comment association changed")
            try:
                receipt = client.workflow_message(
                    current["id"], payload["message"], request_id=event_key
                )
            except APIError as error:
                if error.status_code == 409:
                    run_link = (
                        f"[Run]({config['base_url']}/workflow-runs/{current['id']})"
                    )
                    try:
                        fresh_status = client.workflow_run(current["id"])["status"]
                    except (APIError, ConnectionError, ValueError, KeyError):
                        fresh_status = "unknown"
                    if fresh_status in ("completed", "cancelled"):
                        guidance = f"{run_link} 已结束，不能继续或回退。新增研发工作请创建关联原 Run/PR 的新 Issue；重试此评论不会重新打开原 Run。"
                    elif fresh_status in ("stopped", "failed"):
                        guidance = f"请从 {run_link} 核对效果并继续/回退，再在 Actions 用原评论 ID 重试。"
                    elif fresh_status in ("running", "waiting", "stopping"):
                        guidance = f"请从 {run_link} 等待交接或停止完成，核对可接收输入的 Agent 节点后，再在 Actions 用原评论 ID 重试；若 Run 已结束，应改用关联的新 Issue。"
                    else:
                        guidance = f"{run_link} 状态未确认，请先核对页面中的实际状态和可用操作；不要据此重新创建或重放任务。"
                    notify(
                        repo,
                        number,
                        event_key + ":rejected",
                        "这条补充尚未进入执行：" + guidance,
                        github_call=github_call,
                    )
                raise
            save(state / ("comment-" + str(comment_id) + "-receipt.json"), receipt)
            notify(
                repo,
                number,
                event_key,
                f"补充已保存到当前 Agent 会话：[查看会话]({receipt['conversation_url']})。",
                github_call=github_call,
            )
        else:
            if not current:
                if issue.get("state") != "open":
                    raise ValueError("Only an open Issue may start a new Run")
                snapshot = state / (str(issue["id"]) + "-start.json")
                if snapshot.exists():
                    payload = json.loads(snapshot.read_text())
                else:
                    payload = {
                        "workflow_id": config["workflow_id"],
                        "message": issue["title"] + "\n\n" + (issue.get("body") or ""),
                        "parameters": issue_parameters(issue, repo),
                    }
                    save(snapshot, payload)
                workspace = prepare_workspace(config, issue["id"])
                save(claim, owner_entry)
                current = client.start_workflow(
                    payload["workflow_id"],
                    payload["message"],
                    workspace_path=str(workspace),
                    request_id=key,
                    parameters=payload["parameters"],
                )
            elif current["status"] in ("failed", "stopped"):
                expected = Path(config["workspace_root"]).resolve() / (
                    "github-issue-" + str(issue["id"])
                )
                if Path(current["workspace_path"]).resolve() != expected:
                    raise ValueError("Run workspace does not match the original Issue")
                prepare_workspace(config, issue["id"])
            save(
                state / (str(issue["id"]) + "-run.json"),
                {"id": current["id"], "request_id": key},
            )
            # Acceptance survives an independent Issue notification failure.
            report_run(config, current)
            notify(
                repo,
                number,
                key,
                f"研发任务已保存：[查看运行进度]({config['base_url']}/workflow-runs/{current['id']})。当前状态及可用操作见运行页面。",
                github_call=github_call,
            )
        return current


TERMINAL_RUN_STATUSES = frozenset({"completed", "failed", "cancelled"})
REGENERABLE_TEST_CACHE_DIRS = frozenset(
    {
        "gocache",
        "go-build-cache",
        "dev-cache",
        "go-cache",
        "dev-go",
        "gotmp",
        "dev-tmp",
        "tmp",
        "node-compile-cache",
    }
)


def _dir_bytes(path):
    total = 0
    if path.is_symlink():
        return 0
    if path.is_file():
        return path.stat().st_size
    for dirpath, _, filenames in os.walk(path, followlinks=False):
        for name in filenames:
            entry = Path(dirpath) / name
            try:
                if not entry.is_symlink():
                    total += entry.stat().st_size
            except OSError:
                pass
    return total


def _is_git_ignored_untracked(workspace, relative):
    if not (workspace / ".git").exists():
        return False
    ignored = subprocess.run(
        ["git", "-C", str(workspace), "check-ignore", "--quiet", "--", relative],
        capture_output=True,
    )
    if ignored.returncode != 0:
        return False
    tracked = subprocess.check_output(
        ["git", "-C", str(workspace), "ls-files", "-z", "--", relative],
        timeout=15,
    )
    return tracked == b""


def strip_workspace_caches(workspace, *, dry_run=False):
    """Remove regenerable, git-ignored build/dependency caches inside a task workspace."""
    workspace = Path(workspace)
    removed = []
    freed_bytes = 0
    for name in ("node_modules", "bin"):
        target = workspace / name
        if (
            target.is_dir()
            and not target.is_symlink()
            and _is_git_ignored_untracked(workspace, name)
        ):
            size = _dir_bytes(target)
            if not dry_run:
                shutil.rmtree(target)
            removed.append(name)
            freed_bytes += size
    test_results = workspace / "test-results"
    if (
        test_results.is_dir()
        and not test_results.is_symlink()
        and _is_git_ignored_untracked(workspace, "test-results")
    ):
        for dirpath, dirnames, _ in os.walk(test_results, topdown=True):
            for name in list(dirnames):
                if name in REGENERABLE_TEST_CACHE_DIRS:
                    target = Path(dirpath) / name
                    if target.is_symlink():
                        dirnames.remove(name)
                        continue
                    size = _dir_bytes(target)
                    rel = str(target.relative_to(workspace))
                    if not dry_run:
                        shutil.rmtree(target)
                    removed.append(rel)
                    freed_bytes += size
                    dirnames.remove(name)
    return {"removed": removed, "freed_bytes": freed_bytes}


def _all_workflow_runs(client, workflow_id=""):
    runs = []
    before = ""
    while True:
        page = client.workflow_runs(workflow_id=workflow_id, before=before)
        if not page:
            break
        runs.extend(page)
        if len(page) < 200:
            break
        next_before = page[-1].get("id", "")
        if not next_before or next_before == before:
            break
        before = next_before
    return runs


def _parse_timestamp(value):
    if not value:
        return datetime.fromtimestamp(0, tz=timezone.utc)
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    parsed = datetime.fromisoformat(text)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _known_cache_commits(config):
    state_root = config.get("state_root")
    if not state_root:
        return set()
    cache = Path(state_root) / "checkout.git"
    if not cache.is_dir() or cache.is_symlink():
        return set()
    base = config.get("base", "main")
    result = subprocess.run(
        ["git", "--git-dir", str(cache), "rev-list", base],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode != 0:
        return set()
    return set(result.stdout.splitlines())


def _published_heads_for_runs(client, runs):
    heads = set()
    if not hasattr(client, "workflow_run"):
        return heads
    for run in runs:
        run_id = run.get("id")
        if not run_id:
            continue
        try:
            detail = client.workflow_run(run_id)
        except (APIError, ConnectionError, OSError, ValueError):
            continue
        for step in detail.get("steps", []):
            receipt = step.get("connector_receipt") or {}
            if receipt.get("exit_code") != 0:
                continue
            raw_output = receipt.get("output") or ""
            if not raw_output:
                continue
            try:
                parsed = json.loads(raw_output)
            except ValueError:
                continue
            if isinstance(parsed, dict) and parsed.get("pushed") is True:
                head = parsed.get("head")
                if isinstance(head, str) and re.fullmatch(r"[0-9a-f]{40}", head):
                    heads.add(head)
    return heads


def _has_unpushed_commits(directory, runs, client, cache_commits):
    unpushed = subprocess.check_output(
        [
            "git",
            "-C",
            str(directory),
            "log",
            "--branches",
            "--not",
            "--remotes",
            "--format=%H",
        ],
        text=True,
        stderr=subprocess.DEVNULL,
        timeout=15,
    ).splitlines()
    remaining = [sha for sha in unpushed if sha and sha not in cache_commits]
    if not remaining:
        return False
    published = _published_heads_for_runs(client, runs)
    if not published:
        return True
    covered = set(published)
    for head in published:
        rev = subprocess.run(
            ["git", "-C", str(directory), "rev-list", head],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if rev.returncode == 0:
            covered.update(rev.stdout.splitlines())
    return any(sha not in covered for sha in remaining)


def prune_workspaces(
    config,
    client,
    *,
    strip_caches_only=False,
    keep_latest=5,
    older_than_days=0,
    dry_run=False,
    allow_unpushed=False,
    now=None,
):
    """Safely strip regenerable caches or prune terminal github-issue-* workspaces."""
    if keep_latest < 0 or older_than_days < 0:
        raise ValueError("keep_latest and older_than_days must be nonnegative")
    root = Path(config["workspace_root"]).resolve(strict=True)
    runs_by_workspace = {}
    for run in _all_workflow_runs(client):
        ws_path = run.get("workspace_path") or run.get("workspace") or ""
        if not ws_path:
            continue
        try:
            resolved = str(Path(ws_path).resolve())
        except OSError:
            continue
        runs_by_workspace.setdefault(resolved, []).append(run)

    cache_commits = _known_cache_commits(config)
    cutoff = (
        (now or datetime.now(tz=timezone.utc)) - timedelta(days=older_than_days)
        if older_than_days > 0
        else None
    )
    candidates = []
    skipped = []
    for entry in sorted(root.iterdir()):
        if not entry.name.startswith("github-issue-"):
            continue
        if entry.is_symlink() or not entry.is_dir():
            skipped.append({"workspace": entry.name, "reason": "not_a_directory"})
            continue
        resolved = entry.resolve()
        if not resolved.is_relative_to(root):
            skipped.append({"workspace": entry.name, "reason": "escapes_root"})
            continue
        runs = runs_by_workspace.get(str(resolved), [])
        if not runs:
            skipped.append({"workspace": entry.name, "reason": "untracked_by_platform"})
            continue
        statuses = {r.get("status", "") for r in runs}
        if not statuses.issubset(TERMINAL_RUN_STATUSES):
            skipped.append(
                {
                    "workspace": entry.name,
                    "reason": "non_terminal_run",
                    "statuses": sorted(statuses),
                }
            )
            continue
        latest_updated = max(
            _parse_timestamp(r.get("updated_at") or r.get("updated") or "")
            for r in runs
        )
        candidates.append((latest_updated, entry, runs))

    candidates.sort(key=lambda item: item[0], reverse=True)
    stripped = []
    pruned = []
    total_freed = 0

    for index, (updated_at, directory, runs) in enumerate(candidates):
        if strip_caches_only or index < keep_latest:
            result = strip_workspace_caches(directory, dry_run=dry_run)
            if result["removed"]:
                stripped.append({"workspace": directory.name, **result})
                total_freed += result["freed_bytes"]
            continue
        if cutoff is not None and updated_at >= cutoff:
            result = strip_workspace_caches(directory, dry_run=dry_run)
            if result["removed"]:
                stripped.append({"workspace": directory.name, **result})
                total_freed += result["freed_bytes"]
            continue
        if (directory / ".git").exists():
            try:
                status_lines = [
                    line
                    for line in subprocess.check_output(
                        ["git", "-C", str(directory), "status", "--porcelain"],
                        text=True,
                        stderr=subprocess.DEVNULL,
                        timeout=15,
                    ).splitlines()
                    if line.strip() and not line.startswith("?? workflow-output/")
                ]
                if status_lines:
                    skipped.append({"workspace": directory.name, "reason": "dirty_git"})
                    continue
                if not allow_unpushed and _has_unpushed_commits(
                    directory, runs, client, cache_commits
                ):
                    skipped.append(
                        {"workspace": directory.name, "reason": "unpushed_commits"}
                    )
                    continue
            except subprocess.CalledProcessError:
                skipped.append({"workspace": directory.name, "reason": "git_error"})
                continue
        size = _dir_bytes(directory)
        if not dry_run:
            shutil.rmtree(directory)
        pruned.append({"workspace": directory.name, "freed_bytes": size})
        total_freed += size

    return {
        "dry_run": dry_run,
        "pruned": pruned,
        "stripped": stripped,
        "skipped": skipped,
        "freed_bytes": total_freed,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--legacy-config")
    parser.add_argument("--claude-config")
    parser.add_argument(
        "--prune-workspaces",
        action="store_true",
        help="Safely strip caches or prune terminal github-issue-* workspaces instead of forwarding a GitHub event",
    )
    parser.add_argument(
        "--strip-caches-only",
        action="store_true",
        help="With --prune-workspaces, only remove regenerable git-ignored caches while keeping workspace checkouts",
    )
    parser.add_argument(
        "--keep-latest",
        type=int,
        default=5,
        help="With --prune-workspaces, retain this many most recently updated terminal workspaces",
    )
    parser.add_argument(
        "--older-than-days",
        type=int,
        default=0,
        help="With --prune-workspaces, only delete workspaces older than this many days (0 ignores age)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="With --prune-workspaces, report actions without deleting files",
    )
    parser.add_argument(
        "--allow-unpushed",
        action="store_true",
        help="With --prune-workspaces, allow pruning clean terminal workspaces that contain local unpushed commits",
    )
    args = parser.parse_args()
    config = json.loads(args.config.read_text())
    if args.prune_workspaces:
        token = Path(config["token_file"]).read_text().strip()
        client = Client(config["base_url"], token, timeout=60)
        report = prune_workspaces(
            config,
            client,
            strip_caches_only=args.strip_caches_only,
            keep_latest=args.keep_latest,
            older_than_days=args.older_than_days,
            dry_run=args.dry_run,
            allow_unpushed=args.allow_unpushed,
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return
    if "retired_through_issue" in config:
        raise ValueError("The legacy entry is retired")
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    entry = event_input(config, os.environ, event)
    if entry is None:
        print("Platform output ignored")
        return
    token = Path(config["token_file"]).read_text().strip()
    client = Client(config["base_url"], token, timeout=60)
    number, comment_id = entry
    result = forward(
        config, client, number, comment_id, args.legacy_config, args.claude_config
    )
    if comment_id:
        report_run(config, result)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, APIError, ConnectionError, subprocess.SubprocessError) as error:
        sys.exit(failure_diagnostic(error))
