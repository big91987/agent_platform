#!/usr/bin/env python3
"""Fixed repository operations for the platform Workflow example, not CI routing."""

import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import time
from pathlib import Path

from materials import install_material, verify_material


def git(workspace, *args):
    result = subprocess.run(
        [
            "git",
            "-C",
            str(workspace),
            *(
                [
                    "-c",
                    "credential.helper=",
                    "-c",
                    "credential.helper=!gh auth git-credential",
                ]
                if os.environ.get("GH_TOKEN") and args[0] in ("fetch", "push")
                else []
            ),
            *args,
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=90,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )
    return result.stdout.strip()


def remote_repository(value):
    match = re.fullmatch(
        r"(?:https://github\.com/|git@github\.com:)([\w.-]+/[\w.-]+?)(?:\.git)?", value
    )
    if not match:
        raise ValueError("origin must be credential-free GitHub HTTPS or SSH")
    return match[1]


def branch_for(run):
    if not re.fullmatch(r"[a-f0-9]{32}", run.get("run_id", "")):
        raise ValueError("valid platform run_id required")
    return "workflow/" + run["run_id"]


def task_docs(run):
    branch_for(run)  # Validate the stable Run identity before constructing paths.
    return "docs/workflow/runs/" + run["run_id"]


def published_head(run, branch):
    for step in reversed(run.get("previous_results", [])):
        if step.get("node_id") != "publish":
            continue
        receipt = step.get("connector_receipt", {})
        if step.get("status") != "completed" or receipt.get("exit_code") != 0:
            raise ValueError(
                "Last publication failed or is uncertain; inspect it before integration"
            )
        try:
            output = json.loads(receipt.get("output", ""))
        except (ValueError, TypeError):
            raise ValueError(
                "Last publication receipt is invalid; no integration attempted"
            ) from None
        if (
            not isinstance(output, dict)
            or output.get("branch") != branch
            or output.get("pushed") is not True
            or not re.fullmatch(r"[a-f0-9]{40}", str(output.get("head", "")))
        ):
            raise ValueError(
                "Last publication receipt does not identify this candidate"
            )
        return output["head"]
    return None


def integrate_published_base(workspace, run, base, head):
    if git(workspace, "rev-parse", "HEAD") != head:
        raise ValueError(
            "Task HEAD differs from its last publication; inspect before preparing again"
        )
    git(workspace, "check-ref-format", "--branch", base)
    pending = subprocess.run(
        ["git", "-C", str(workspace), "rev-parse", "--verify", "MERGE_HEAD"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if pending.returncode == 0:
        # A lost prepare receipt must not fetch a moving base or replay the merge.
        target = pending.stdout.strip()
        if target != git(workspace, "rev-parse", "origin/" + base):
            raise ValueError(
                "Pending merge differs from the prepared base; inspect without replay"
            )
        conflicts = git(workspace, "diff", "--name-only", "--diff-filter=U", "-z")
        return {
            "integration_base": target,
            "integration_pending": True,
            "integration_conflicts": [name for name in conflicts.split("\0") if name],
        }
    if pending.returncode != 128:
        raise ValueError("Unable to inspect pending integration; no merge attempted")
    if git(workspace, "diff", "--cached", "--name-only"):
        raise ValueError(
            "Task has staged changes; preserve and inspect them before integration"
        )
    paths = subprocess.check_output(
        ["git", "-C", str(workspace), "diff", "HEAD", "--name-only", "-z"]
    ) + subprocess.check_output(
        [
            "git",
            "-C",
            str(workspace),
            "ls-files",
            "--others",
            "--exclude-standard",
            "-z",
        ]
    )
    prefix = task_docs(run).encode() + b"/"
    if any(not name.startswith(prefix) for name in paths.split(b"\0") if name):
        raise ValueError(
            "Task has uncommitted product changes; preserve them before integrating its base"
        )
    git(
        workspace,
        "fetch",
        "origin",
        "+refs/heads/" + base + ":refs/remotes/origin/" + base,
    )
    target = git(workspace, "rev-parse", "origin/" + base)
    try:
        git(workspace, "merge", "--no-commit", "--no-ff", target)
    except subprocess.CalledProcessError:
        # Content conflicts are preparation output, not a completed integration.
        # Preserve the index and files; development edits them before fixed tests.
        conflicts = git(workspace, "diff", "--name-only", "--diff-filter=U", "-z")
        if not conflicts or git(workspace, "rev-parse", "MERGE_HEAD") != target:
            raise
        return {
            "integration_base": target,
            "integration_pending": True,
            "integration_conflicts": [name for name in conflicts.split("\0") if name],
        }
    # Git may report already integrated; neither path commits or pushes.
    pending = subprocess.run(
        ["git", "-C", str(workspace), "rev-parse", "--verify", "MERGE_HEAD"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    return {"integration_base": target, "integration_pending": pending.returncode == 0}


def ignore_run_command_logs(workspace, run_id):
    # The platform exports prior command output here for local inspection.
    # Keep those exact Run-local logs out of Git-based candidate selection.
    exclude = Path(
        git(
            workspace,
            "rev-parse",
            "--path-format=absolute",
            "--git-path",
            "info/exclude",
        )
    )
    if exclude.is_symlink() or exclude.parent.is_symlink():
        raise ValueError("Git local exclude path must not be a symlink")
    entry = f"/workflow-output/{run_id}/command-*.log".encode()
    original = exclude.read_bytes() if exclude.exists() else b""
    if entry not in original.splitlines():
        exclude.parent.mkdir(parents=True, exist_ok=True)
        with exclude.open("ab") as entries:
            if original and not original.endswith(b"\n"):
                entries.write(b"\n")
            entries.write(entry + b"\n")


def prepare(workspace, run, base, scoped_docs=False):
    branch = branch_for(run)
    ignore_run_command_logs(workspace, run["run_id"])
    current = git(workspace, "branch", "--show-current")
    if current == branch:
        head = published_head(run, branch)
        integration = (
            integrate_published_base(workspace, run, base, head) if head else {}
        )
        return {
            "branch": branch,
            "head": git(workspace, "rev-parse", "HEAD"),
            "continued": True,
            **integration,
            **({"document_root": task_docs(run)} if scoped_docs else {}),
        }
    if git(workspace, "status", "--porcelain"):
        raise ValueError(
            "Workspace has existing changes; choose a clean dedicated checkout. Nothing was reset."
        )
    git(workspace, "check-ref-format", "--branch", base)
    git(
        workspace,
        "fetch",
        "origin",
        "+refs/heads/" + base + ":refs/remotes/origin/" + base,
    )
    git(workspace, "checkout", "-b", branch, "origin/" + base)
    return {
        "branch": branch,
        "base": base,
        "head": git(workspace, "rev-parse", "HEAD"),
        **({"document_root": task_docs(run)} if scoped_docs else {}),
    }


def prepare_trellis(workspace, executable, version):
    environment = dict(os.environ)
    environment.pop("GH_TOKEN", None)
    actual = subprocess.check_output(
        [executable, "--version"], text=True, timeout=15, env=environment
    ).strip()
    if actual != version:
        raise ValueError(
            "Trellis version differs from installed Connector; upgrade through the installer"
        )
    trellis = workspace / ".trellis"
    initialized = (trellis / "scripts/get_context.py").is_file()
    if not initialized:
        if trellis.exists():
            raise ValueError(
                "Incomplete existing Trellis installation; repair with Trellis before retrying"
            )
        subprocess.run(
            [
                executable,
                "init",
                "--codex",
                "--yes",
                "--skip-existing",
                "--user",
                "workflow",
            ],
            cwd=workspace,
            env=environment,
            check=True,
            capture_output=True,
            text=True,
            timeout=120,
        )
        # Native platform Skill selection is authoritative. Generated host adapters,
        # personal journals, and local Trellis task state are not shared artifacts.
        ignore = workspace / ".gitignore"
        if ignore.is_symlink():
            raise ValueError("Material ignore file must not be a symlink")
        original = ignore.read_text() if ignore.exists() else ""
        patterns = [
            "/.agents/",
            "/.codex/",
            "/.trellis/workspace/",
            "/.trellis/tasks/",
            "/.trellis/.runtime/",
            "/.trellis/.developer",
        ]
        missing = [line for line in patterns if line not in original.splitlines()]
        if missing:
            ignore.write_text(
                original.rstrip()
                + "\n\n# Local Trellis execution state\n"
                + "\n".join(missing)
                + "\n"
            )
        config = trellis / "config.yaml"
        config.write_text(
            config.read_text()
            + "\n# Git publishing belongs to the platform Connector.\nsession_auto_commit: false\ncodex:\n  dispatch_mode: inline\n"
        )
    version_file = trellis / ".version"
    if not version_file.is_file() or version_file.read_text().strip() != version:
        raise ValueError(
            "Trellis project asset version differs; inspect trellis update --dry-run, "
            "upgrade with the pinned CLI and preserve local changes before retrying"
        )
    subprocess.run(
        [sys.executable, str(trellis / "scripts/get_context.py"), "--mode", "packages"],
        cwd=workspace,
        env=environment,
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return {
        "version": actual,
        "initialized": not initialized,
        "spec_root": ".trellis/spec",
    }


def check_publish_files(workspace, exclude_runtime=False):
    root = workspace.resolve()
    # Inspect what git add --all would include, including currently staged files.
    if exclude_runtime:
        from architecture_review import load_candidate_runtime

        names = [
            os.fsdecode(path)
            for path in load_candidate_runtime().candidate_paths(workspace)
        ]
    else:
        names = (
            subprocess.check_output(
                [
                    "git",
                    "-C",
                    str(workspace),
                    "ls-files",
                    "-co",
                    "--exclude-standard",
                    "-z",
                ]
            )
            .decode()
            .split("\0")
        )
    for name in set(filter(None, names)):
        file = workspace / name
        if not file.exists():
            continue
        if not file.resolve().is_relative_to(root):
            raise ValueError("Refusing workspace-external symlink: " + name)
        if file.is_dir():
            raise ValueError(
                "Submodule/directory staging requires separate review: " + name
            )
        if file.stat().st_size > 5 * 1024 * 1024:
            raise ValueError("Artifact exceeds publication limit: " + name)
        check_publish_blob(name, file.read_bytes())


# Separate literal prefixes let the regex engine skip unrelated bytes in
# large attachments. Every pattern still scans the entire blob, including PNGs.
_PRIVATE_PATTERNS = (
    re.compile(rb"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    re.compile(rb"gh[pousr]_[A-Za-z0-9]{30,}"),
    re.compile(rb"github_pat_[A-Za-z0-9_]{30,}"),
)


def check_publish_blob(name, raw):
    if Path(name).name in (
        ".env",
        "auth.json",
        "credentials.json",
        "id_rsa",
        "id_ed25519",
    ) or any(
        part
        in (
            "node_modules",
            ".codex",
            ".aws",
            ".workflow-evidence",
            ".workflow-input",
        )
        for part in Path(name).parts
    ):
        raise ValueError("Refusing local credentials/cache artifact: " + name)
    if len(raw) > 5 * 1024 * 1024:
        raise ValueError(
            "Artifact exceeds this example's 5 MiB publication limit: " + name
        )
    if any(pattern.search(raw) for pattern in _PRIVATE_PATTERNS):
        raise ValueError("Potential private credential in " + name)


def delivery_artifacts(workspace, run):
    directory = (workspace / task_docs(run)).resolve()
    if directory != workspace.resolve() / task_docs(run):
        raise ValueError("Task document directory escapes workspace")
    qa = next(
        (
            step
            for step in reversed(run.get("previous_results", []))
            if step.get("node_id") == "qa"
        ),
        None,
    )
    if (
        not qa
        or qa.get("status") != "completed"
        or qa.get("result", {}).get("route") != "next"
    ):
        raise ValueError("Missing completed QA handoff for this delivery")
    artifacts = qa["result"].get("artifacts", [])
    if not artifacts:
        raise ValueError("QA handoff has no evidence artifacts")
    for name in [*artifacts, task_docs(run) + "/pr.md"]:
        path = Path(name)
        actual = (workspace / path).resolve()
        if (
            path.is_absolute()
            or not actual.is_relative_to(directory)
            or not actual.is_file()
        ):
            raise ValueError(
                "Delivery artifact must be a file in this task's document directory: "
                + name
            )
        if not actual.stat().st_size:
            raise ValueError("Empty delivery artifact: " + name)


class ReviewedSourceChanged(ValueError):
    pass


class InvalidQAEvidence(ValueError):
    pass


class ExecutableQACopies(InvalidQAEvidence):
    def __init__(self, copies):
        self.copies = copies
        super().__init__(
            "Executable QA text (Git 100755); remove execute bits from: "
            + ", ".join(sorted(copies)[:20])
        )


def package_qa_text(workspace, name, oid):
    """Strip inherited execute bits on a freshly added, declared data copy only."""
    from report_publication import directory

    path = workspace / name
    try:
        parent = directory(path.parent)
        try:
            fd = os.open(
                path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent
            )
        finally:
            os.close(parent)
        with os.fdopen(fd, "rb") as source:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or info.st_uid != os.geteuid()
                or info.st_mode & 0o7000
                or not 0 < info.st_size <= 5 * 1024 * 1024
            ):
                raise InvalidQAEvidence(
                    "Use an independent plain text copy for: " + name
                )
            data = source.read(info.st_size + 1)
            if hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest() != oid:
                raise InvalidQAEvidence("QA attachment changed during handoff: " + name)
            check_publish_blob(name, data)
            os.fchmod(fd, stat.S_IMODE(info.st_mode) & ~0o111)
    except OSError as error:
        raise InvalidQAEvidence(
            "Could not open a safe QA text copy: " + name
        ) from error
    print(json.dumps({"qa_text_execute_bits_removed": name, "blob": oid}))


def latest_development_handoff(steps):
    return next(
        (
            step["result"]
            for step in reversed(steps)
            if step.get("node_id", step.get("node")) == "development"
            and step.get("status") == "completed"
            and (step.get("result") or {}).get("route") == "next"
        ),
        {},
    )


def visual_screenshot_pairs(result):
    params = result.get("params") or {}
    mode = params.get("visual_evidence")
    if mode in (None, "not_applicable"):
        return
    before, after = params.get("before"), params.get("after")
    if (
        mode != "before_after"
        or not isinstance(before, list)
        or not isinstance(after, list)
        or not before
        or len(before) != len(after)
    ):
        raise ValueError(
            "Visual delivery requires paired before and after screenshots. "
            "Only matching pairs belong in before and after; put supplemental images in artifacts."
        )
    return before, after


def verify_visual_evidence(workspace, run, tree, screenshot_tree, result):
    pairs = visual_screenshot_pairs(result)
    if not pairs:
        return
    before, after = pairs
    repo_name = remote_repository(git(workspace, "remote", "get-url", "origin"))
    branch = branch_for(run)
    directory = task_docs(run)
    pr = directory + "/pr.md"
    body = git(workspace, "show", f"{tree}:{pr}")
    embedded = set(re.findall(r"!\[[^\]\r\n]*\]\(([^)\s]+)\)", body))
    declared = set(result.get("artifacts", []))
    seen = set()
    for name in before + after:
        if (
            not isinstance(name, str)
            or not re.fullmatch(r"[A-Za-z0-9/._-]+[.]png", name)
            or not name.startswith(directory + "/")
            or Path(name).as_posix() != name
            or ".." in Path(name).parts
            or name not in declared
        ):
            raise ValueError("Screenshots must be PNG files in the delivery handoff")
        if name in seen:
            raise ValueError("Before and after screenshots must be distinct files")
        seen.add(name)
        entry = git(
            workspace, "--literal-pathspecs", "ls-tree", screenshot_tree, "--", name
        )
        if not entry.startswith("100644 blob "):
            raise ValueError("Screenshot missing from the reviewed candidate: " + name)
        output = subprocess.check_output(
            ["git", "-C", str(workspace), "show", f"{screenshot_tree}:{name}"]
        )
        if not output.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValueError("Screenshot is not a PNG: " + name)
        if (
            not {
                f"https://raw.githubusercontent.com/{repo_name}/{branch}/{name}",
                f"https://github.com/{repo_name}/blob/{branch}/{name}?raw=true",
            }
            & embedded
        ):
            raise ValueError(
                "Embed each delivered screenshot directly in the PR body: " + name
            )


def verify_reviewed_tree(workspace, run, tree, *, pr_ready=True):
    steps = run["previous_results"]

    positions = {
        step.get("node_id", step.get("node")): index for index, step in enumerate(steps)
    }
    if "code_review" not in positions:
        raise ValueError("Missing completed platform code-review receipt")
    review_index = positions["code_review"]
    review = steps[review_index]
    receipt = review.get("connector_receipt") or {}
    if (
        review.get("status") != "completed"
        or receipt.get("exit_code") != 0
        or receipt.get("log", {}).get("truncated")
    ):
        raise ValueError("Missing completed platform code-review receipt")
    summary = json.loads(receipt["output"])
    candidate = summary.get("candidate", "")
    if (
        summary.get("exit_code") != 0
        or summary.get("source_unchanged") is not True
        or not re.fullmatch("[0-9a-f]{40}", candidate)
    ):
        raise ValueError("Code-review receipt does not identify a reviewed candidate")

    directory = task_docs(run)
    pr = directory + "/pr.md"
    extensions = {
        ".md",
        ".json",
        ".csv",
        ".txt",
        ".log",
        ".html",
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
        ".pdf",
    }
    qa_steps = [
        step
        for step in steps[review_index + 1 :]
        if step.get("node_id", step.get("node")) == "qa"
    ]
    if (
        not qa_steps
        or qa_steps[-1].get("status") != "completed"
        or (qa_steps[-1].get("result") or {}).get("route") != "next"
    ):
        raise ValueError("Missing completed QA handoff after the current code review")
    latest_artifacts = set(qa_steps[-1]["result"].get("artifacts", []))
    entries = set()
    executable = {}
    problems = {}
    files = git(
        workspace, "--literal-pathspecs", "ls-tree", "-rlz", tree, "--", directory
    )
    for entry in files.split("\0"):
        if entry:
            metadata, name = entry.split("\t", 1)
            mode, kind, oid, size = metadata.split()
            if mode not in ("100644", "100755") or kind != "blob":
                problems[name] = "not a regular file (Git " + mode + ")"
            elif not 0 < int(size) <= 5 * 1024 * 1024:
                problems[name] = "expected 1 byte to 5 MiB, got " + size + " bytes"
            elif mode == "100755":
                executable[name] = oid
                problems[name] = "executable (Git 100755), remove execute bits"
            else:
                entries.add(name)

    def qa_artifact_allowed(name):
        path = Path(name)
        return (
            path.is_relative_to(directory)
            and ".." not in path.parts
            and path.as_posix() == name
            and path.suffix.lower() in extensions
        )

    invalid = []
    copies = {}
    previous = {
        name
        for step in qa_steps[:-1]
        for name in (step.get("result") or {}).get("artifacts", [])
    }
    for name in sorted(latest_artifacts):
        if not qa_artifact_allowed(name):
            invalid.append(
                name + ": use a supported file in this task's docs, e.g. script.sh.txt"
            )
        elif (
            name in executable
            and name not in previous
            and name.startswith(directory + "/qa/")
            and Path(name).suffix.lower() in (".txt", ".log")
        ):
            copies[name] = executable[name]
        elif name not in entries:
            invalid.append(
                name + ": " + problems.get(name, "missing from Git candidate")
            )
    if invalid:
        raise InvalidQAEvidence("Invalid QA attachments: " + "; ".join(invalid[:20]))
    evidence = set()
    # Report can request additional QA for the same candidate. Retain evidence
    # already handed off against that review; a new review resets the scope.
    for step in qa_steps:
        if step.get("status") != "completed":
            continue
        for name in (step.get("result") or {}).get("artifacts", []):
            if qa_artifact_allowed(name):
                evidence.add(name)

    # Use Git's tree modes and blob IDs, so executable-bit changes, links,
    # staged content and deletions cannot hide behind equal file bytes.
    raw = git(
        workspace, "diff-tree", "-r", "-z", "--raw", "--no-renames", candidate, tree
    )
    fields = raw.rstrip("\0").split("\0") if raw else []
    changed = []
    added_evidence = set()
    added_report = set()
    for metadata, name in zip(fields[::2], fields[1::2], strict=True):
        _, new_mode, _, _, status = metadata.split()
        if new_mode == "100644" and name == pr and status in ("A", "M"):
            if status == "A" and pr in entries:
                added_report.add(pr)
            continue
        if new_mode == "100755" and status == "A" and name in copies:
            added_evidence.add(name)
            continue
        if new_mode == "100644" and status == "A" and name in evidence:
            added_evidence.add(name)
            continue
        changed.append(name)
    if changed:
        raise ReviewedSourceChanged(
            "Reviewed source changed. Return through development, fixed tests and architecture review: "
            + ", ".join(changed[:20])
        )
    if copies:
        if not copies.keys() <= added_evidence:
            raise InvalidQAEvidence(
                "Previously reviewed evidence must not be executable (Git 100755)"
            )
        raise ExecutableQACopies(copies)
    if pr_ready and pr not in entries:
        raise InvalidQAEvidence("Missing or invalid delivery document: " + pr)
    if latest_artifacts.isdisjoint(added_evidence):
        raise InvalidQAEvidence(
            "Latest QA handoff has no new evidence for the reviewed candidate"
        )
    if not pr_ready:
        return (added_evidence & entries) | added_report
    development = latest_development_handoff(steps[:review_index])
    if "visual_evidence" in (development.get("params") or {}):
        verify_visual_evidence(workspace, run, tree, candidate, development)
    else:
        # A frozen rev22 Run may still use the QA-owned screenshot contract.
        verify_visual_evidence(workspace, run, tree, tree, qa_steps[-1]["result"])


def publish(workspace, run, scoped_docs=False, materials=False, reviewed_source=False):
    if materials:
        verify_material(workspace, run)
    branch = branch_for(run)
    if git(workspace, "branch", "--show-current") != branch:
        raise ValueError(
            "Current branch does not belong to this Run; no commit or push performed"
        )
    if scoped_docs and not reviewed_source:
        delivery_artifacts(workspace, run)
    elif (
        not scoped_docs
    ):  # Frozen installations keep their previous path contract until upgraded.
        for name in ("docs/workflow/qa.md", "docs/workflow/pr.md"):
            if not (workspace / name).is_file():
                raise ValueError("Missing delivery artifact: " + name)
    if git(workspace, "diff", "--name-only", "--diff-filter=U"):
        raise ValueError(
            "Base integration has unresolved conflicts; no publication attempted"
        )
    check_publish_files(workspace, exclude_runtime=reviewed_source)
    if reviewed_source:
        from architecture_review import load_candidate_runtime

        load_candidate_runtime().stage_candidate(workspace)
        verify_reviewed_tree(workspace, run, git(workspace, "write-tree"))
    else:
        git(workspace, "add", "--all")
    pending_merge = subprocess.run(
        ["git", "-C", str(workspace), "rev-parse", "--verify", "MERGE_HEAD"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if (
        git(workspace, "diff", "--cached", "--name-only")
        or pending_merge.returncode == 0
    ):
        title = run.get("input", "Workflow delivery").splitlines()[0][:120]
        git(workspace, "commit", "-m", title)
    head = git(workspace, "rev-parse", "HEAD")
    if reviewed_source:
        verify_reviewed_tree(workspace, run, head)
    git(workspace, "push", "origin", head + ":refs/heads/" + branch)
    return {
        "branch": branch,
        "head": head,
        "pushed": True,
    }


def regression_input(
    workspace,
    run,
    command,
    *,
    change_context=None,
    previous=None,
    reviewed_source=False,
):
    """Read one candidate per boundary, including for legacy and attachment comparisons."""
    from architecture_review import load_candidate_runtime

    runtime = load_candidate_runtime()
    directory = task_docs(run)
    reports = {
        directory + "/development.md",
        directory + "/development-note.md",
        directory + "/implementation.md",
        directory + "/development/implementation.md",
    }
    candidate = runtime.candidate_commit(workspace)
    tree = runtime.git(workspace, "ls-tree", "-r", "-z", candidate)
    # Exclude only this Run's reserved Markdown reports. Preserve content,
    # executable bits, paths, config and all validation inputs.
    entries = [entry for entry in tree.split(b"\0") if entry]
    fingerprint = dict(
        commit=git(workspace, "rev-parse", "HEAD"),
        integrations=git(workspace, "rev-parse", "--revs-only", "MERGE_HEAD"),
        command=command,
        files=runtime.candidate_snapshot(workspace),
    )
    if change_context:
        fingerprint["change_context"] = change_context

    def key(*, legacy=False, release_files=()):
        files = fingerprint["files"].copy()
        retained = []
        for entry in entries:
            mode, _, raw_path = entry.partition(b"\t")
            path = os.fsdecode(raw_path)
            review_note = not legacy and re.fullmatch(
                re.escape(directory)
                + r"/development/review-evidence-[a-zA-Z0-9_-]+[.]md",
                path,
            )
            if (
                (path in reports or review_note or path in release_files)
                and mode.startswith(b"100644 blob ")
                and not (workspace / path).is_symlink()
            ):
                files.pop(path, None)
            else:
                retained.append(entry)
        data = json.dumps({**fingerprint, "files": files}, sort_keys=True).encode()
        return hashlib.sha256(data + b"\0" + b"\0".join(retained)).hexdigest()

    digest = key()
    if previous:
        wanted, seq = previous
        if wanted == digest or wanted == key(legacy=True):
            return wanted, seq
        if reviewed_source:
            try:
                attachments = verify_reviewed_tree(
                    workspace, run, candidate, pr_ready=False
                )
            except (KeyError, ValueError, subprocess.CalledProcessError):
                attachments = ()
            if attachments and key(release_files=attachments) == wanted:
                return wanted, seq
    return digest, None


def previous_regression(run):
    """Follow consecutive reuse receipts back to a successful command in this Run."""
    expected = None
    for step in reversed(run.get("previous_results", [])):
        if step.get("node_id") != "tests":
            continue
        receipt = step.get("connector_receipt")
        result = step.get("result")
        seq = step.get("seq")
        if (
            step.get("status") != "completed"
            or type(seq) is not int
            or seq <= 0
            or not isinstance(result, dict)
            or result.get("route") != "next"
            or not isinstance(receipt, dict)
            or receipt.get("kind") != "command"
            or type(receipt.get("exit_code")) is not int
            or receipt["exit_code"] != 0
            or not isinstance(receipt.get("log"), dict)
            or receipt["log"].get("truncated") is not False
        ):
            return None
        try:
            header = json.loads(receipt["output"].splitlines()[0])
            digest = header["fixed_test_input"]
            if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
                return None
            if header["mode"] == "executed":
                return (digest, seq) if expected in (None, (digest, seq)) else None
            origin = header.get("original_seq")
            if (
                header["mode"] != "reused"
                or type(origin) is not int
                or not 0 < origin < seq
            ):
                return None
            if expected and expected != (digest, origin):
                return None
            expected = (digest, origin)
        except (AttributeError, IndexError, KeyError, TypeError, ValueError):
            return None
    return None


def failed_regression_for_recheck(run):
    for step in reversed(run.get("previous_results", [])):
        if step.get("node_id") != "tests":
            continue
        receipt = step.get("connector_receipt") or {}
        exit_code = receipt.get("exit_code")
        output = receipt.get("output")
        if (
            step.get("status") == "completed"
            and (step.get("result") or {}).get("route") == "failed"
            and receipt.get("kind") == "command"
            and type(exit_code) is int
            and exit_code > 0
            and (receipt.get("log") or {}).get("truncated") is False
            and isinstance(output, str)
            and output.strip()
        ):
            return step["seq"], output
        break
    raise ValueError(
        "Host browser recheck requires the latest fixed regression to have a retained failure"
    )


def run_tests(
    workspace,
    run,
    command,
    base="main",
    *,
    reuse_pass=False,
    quick_command=None,
    incremental=False,
    reviewed_source=False,
):
    started = time.monotonic()
    scope = (
        "incremental"
        if incremental
        else (run.get("parameters") or {}).get("test_scope", "full")
    )
    if scope not in ("quick", "full", "incremental") or (
        scope == "incremental" and not incremental
    ):
        raise ValueError("Test scope must be quick or full")
    if scope == "quick":
        if quick_command is None:
            raise ValueError("This workflow has no configured quick test suite")
        command = quick_command
    verify_material(workspace, run)
    if (
        not isinstance(command, list)
        or not command
        or any(not isinstance(x, str) or not x or "\0" in x for x in command)
    ):
        raise ValueError("Fixed test command must be a non-empty argv array")
    if reviewed_source:
        visual_screenshot_pairs(
            latest_development_handoff(run.get("previous_results", []))
        )
        check_publish_files(workspace, exclude_runtime=True)
    pending = subprocess.run(
        ["git", "-C", str(workspace), "rev-parse", "--verify", "MERGE_HEAD"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    conflicts = (
        [
            name
            for name in git(
                workspace, "diff", "--name-only", "--diff-filter=U", "-z"
            ).split("\0")
            if name
        ]
        if pending.returncode == 0
        else []
    )
    change_context = {}
    if incremental and any(
        step.get("node_id", step.get("node")) == "prepare"
        for step in run.get("previous_results", [])
    ):
        from architecture_review import prepared_head

        baseline = prepared_head(run)
        git(workspace, "cat-file", "-e", baseline + "^{commit}")
        change_context = {
            "HARNESS_BASE_COMMIT": baseline,
            "HARNESS_TASK_DOCUMENTS": task_docs(run),
        }
    digest = None
    if reuse_pass and not conflicts:
        prepared = time.monotonic()
        digest, original = regression_input(
            workspace,
            run,
            command,
            change_context=change_context,
            previous=previous_regression(run),
            reviewed_source=reviewed_source,
        )
        print(
            json.dumps(
                {
                    "fixed_test_input": digest,
                    "preflight_ms": round((prepared - started) * 1000),
                    "fingerprint_ms": round((time.monotonic() - prepared) * 1000),
                    "mode": "reused" if original else "executed",
                    **(
                        {"test_scope": scope}
                        if quick_command is not None or incremental
                        else {}
                    ),
                    **({"original_seq": original} if original else {}),
                    **(
                        {"base_commit": change_context["HARNESS_BASE_COMMIT"]}
                        if change_context
                        else {}
                    ),
                }
            ),
            flush=True,
        )
        if original:
            return 0
    elif quick_command is not None or incremental:
        header = {"test_scope": scope, "mode": "executed"}
        if change_context:
            header["base_commit"] = change_context["HARNESS_BASE_COMMIT"]
        print(json.dumps(header), flush=True)
    if conflicts:
        branch = branch_for(run)
        if (
            git(workspace, "branch", "--show-current") != branch
            or published_head(run, branch) != git(workspace, "rev-parse", "HEAD")
            or git(workspace, "rev-parse", "MERGE_HEAD")
            != git(workspace, "rev-parse", "origin/" + base)
        ):
            raise ValueError("Conflict resolution is not the prepared task integration")
        # Native Agents can edit files but cannot write .git. The configured
        # test Connector records their resolution; it never commits or pushes.
        git(workspace, "--literal-pathspecs", "diff", "--check", "--", *conflicts)
        git(workspace, "--literal-pathspecs", "add", "--", *conflicts)
        print(json.dumps({"integration_resolution_staged": conflicts}), flush=True)
    environment = dict(os.environ)
    environment.pop("GH_TOKEN", None)
    for key in ("HARNESS_BASE_COMMIT", "HARNESS_TASK_DOCUMENTS"):
        environment.pop(key, None)
    environment.update(change_context)
    launched = time.monotonic()
    code = subprocess.run(
        command, cwd=workspace, stdin=subprocess.DEVNULL, env=environment
    ).returncode
    if digest:
        finished = time.monotonic()
        timing = {"command_ms": round((finished - launched) * 1000)}
        if code == 0:
            after, _ = regression_input(
                workspace, run, command, change_context=change_context
            )
            timing["recheck_ms"] = round((time.monotonic() - finished) * 1000)
        # Timing is diagnostic only. It never changes input matching or the exit status.
        print("\n" + json.dumps({"fixed_test_timing": timing}), flush=True)
        if code == 0 and after != digest:
            raise ValueError("Fixed regression inputs changed during execution")
    return code


def prepare_material(workspace, run, repository):
    receipt = install_material(workspace, run, repository)
    if receipt:
        ignore = workspace / ".gitignore"
        if ignore.is_symlink():
            raise ValueError("Material ignore file must not be a symlink")
        original = ignore.read_text() if ignore.exists() else ""
        if "/.workflow-input/" not in original.splitlines():
            ignore.write_text(
                original.rstrip()
                + "\n\n# Private, pinned Workflow input materials\n/.workflow-input/\n"
            )
    return receipt


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "operation",
        choices=[
            "prepare",
            "publish",
            "verify",
            "browser-recheck",
            "check-qa",
            "check-reviewed",
            "review-feedback",
        ],
    )
    parser.add_argument("--repository")
    parser.add_argument("--reviewed-source", action="store_true")
    parser.add_argument("--base", default="main")
    parser.add_argument("--task-docs", action="store_true")
    parser.add_argument("--materials", action="store_true")
    parser.add_argument("--test-command")
    parser.add_argument("--quick-test-command")
    parser.add_argument("--incremental", action="store_true")
    parser.add_argument("--reuse-passed-tests", action="store_true")
    parser.add_argument("--trellis-executable")
    parser.add_argument("--trellis-version")
    parser.add_argument("--development-setup-json")
    parser.add_argument("--project-browser-runtime", type=Path)
    args = parser.parse_args()
    if args.operation == "review-feedback":
        from architecture_review import review_feedback

        run = json.load(sys.stdin)
        if Path(run["workspace_path"]).resolve() != Path.cwd():
            raise ValueError("Run workspace and process directory differ")
        feedback = review_feedback(run)
        print(json.dumps(feedback, ensure_ascii=False))
        raise SystemExit(0 if feedback["reason"] == "review_findings" else 20)
    if args.operation in ("check-qa", "check-reviewed"):
        from architecture_review import load_candidate_runtime

        run = json.load(sys.stdin)
        if Path(run["workspace_path"]).resolve() != Path.cwd():
            raise ValueError("Run workspace and process directory differ")
        try:
            candidate = load_candidate_runtime().candidate_commit
            try:
                verify_reviewed_tree(
                    Path.cwd(),
                    run,
                    candidate(),
                    pr_ready=args.operation == "check-reviewed",
                )
            except ExecutableQACopies as error:
                if args.operation != "check-qa":
                    raise
                for name, oid in error.copies.items():
                    package_qa_text(Path.cwd(), name, oid)
                verify_reviewed_tree(Path.cwd(), run, candidate(), pr_ready=False)
            check_publish_files(Path.cwd(), exclude_runtime=True)
        except (InvalidQAEvidence, ReviewedSourceChanged) as error:
            print(error)
            raise SystemExit(10)
        return
    if not args.repository:
        parser.error("--repository is required")
    run = json.load(sys.stdin)
    workspace = Path(run["workspace_path"]).resolve()
    if workspace != Path.cwd().resolve():
        raise ValueError("Run workspace and process directory differ")
    if (
        remote_repository(git(workspace, "remote", "get-url", "origin"))
        != args.repository
    ):
        raise ValueError("Workspace origin differs from configured repository")
    if args.operation == "verify":
        if not args.test_command:
            raise ValueError("Fixed test argv required")
        raise SystemExit(
            run_tests(
                workspace,
                run,
                json.loads(args.test_command),
                args.base,
                reuse_pass=args.reuse_passed_tests,
                quick_command=json.loads(args.quick_test_command)
                if args.quick_test_command
                else None,
                incremental=args.incremental,
                reviewed_source=args.reviewed_source,
            )
        )
    if args.operation == "browser-recheck":
        command = json.loads(args.test_command or "null")
        if (
            not isinstance(command, list)
            or not command
            or any(
                not isinstance(arg, str) or not arg or "\0" in arg for arg in command
            )
        ):
            raise ValueError("Fixed browser recheck argv required")
        try:
            seq, failed_output = failed_regression_for_recheck(run)
        except ValueError as error:
            print(error, file=sys.stderr)
            raise SystemExit(2) from None
        verify_material(workspace, run)
        print(
            json.dumps({"mode": "browser-recheck", "source_test_seq": seq}), flush=True
        )
        environment = dict(os.environ)
        environment.pop("GH_TOKEN", None)
        raise SystemExit(
            subprocess.run(
                command, cwd=workspace, input=failed_output, text=True, env=environment
            ).returncode
        )
    result = (
        prepare(workspace, run, args.base, args.task_docs)
        if args.operation == "prepare"
        else publish(
            workspace, run, args.task_docs, args.materials, args.reviewed_source
        )
    )
    if args.operation == "prepare" and args.materials:
        material = prepare_material(workspace, run, args.repository)
        if material:
            result["material"] = material
    if args.operation == "prepare" and args.trellis_executable:
        result["trellis"] = prepare_trellis(
            workspace, args.trellis_executable, args.trellis_version
        )
    if args.operation == "prepare" and args.project_browser_runtime:
        from browser_runtime import prepare_workspace

        runtime = prepare_workspace(workspace, args.project_browser_runtime)
        result["development_setup"] = "ready"
        result["project_browser_runtime"] = runtime.name
    if args.operation == "prepare" and args.development_setup_json:
        from development_browser import project_environment

        setup = subprocess.run(
            json.loads(args.development_setup_json),
            cwd=workspace,
            env=project_environment(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        if setup.returncode:
            sys.stderr.buffer.write(setup.stdout[-12_000:])
            raise SystemExit(setup.returncode)
        result["development_setup"] = "ready"
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as error:
        # Keep actionable Git stderr; credentials are env references, never argv.
        print(error.stderr or str(error), file=sys.stderr)
        raise SystemExit(error.returncode)
