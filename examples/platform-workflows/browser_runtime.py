"""Provision a project's locked browser environment during Harness installation."""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from development_browser import project_environment

PACKAGE_FILES = ("package.json", "package-lock.json")
SMOKE = """
const {chromium} = require('playwright');
const {createServer} = require('node:http');
const server = createServer((_, response) => response.end('<h1>Browser ready</h1>'));
(async () => {
  let browser;
  try {
    await new Promise((resolve, reject) => {
      server.once('error', reject);
      server.listen(0, '127.0.0.1', resolve);
    });
    browser = await chromium.launch();
    const page = await browser.newPage();
    await page.goto('http://127.0.0.1:' + server.address().port);
    if (await page.locator('h1').textContent() !== 'Browser ready') throw Error('Unexpected page');
    const png = await page.screenshot();
    if (png.toString('hex', 0, 8) !== '89504e470d0a1a0a') throw Error('Missing PNG screenshot');
    console.log('Browser ready:', browser.version());
  } finally {
    try { await browser?.close(); } finally { server.close(); }
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
"""


def runtime_environment(runtime):
    browser_path = (runtime / "browsers-path").read_text().strip()
    if not Path(browser_path).is_absolute():
        raise ValueError(
            "The preinstalled PLAYWRIGHT_BROWSERS_PATH must be an absolute path"
        )
    return dict(project_environment(), PLAYWRIGHT_BROWSERS_PATH=browser_path)


def install_and_check_chromium(runtime, env):
    # Playwright reuses complete downloads and handles transfer failures itself.
    subprocess.run(
        ["node", "node_modules/playwright/cli.js", "install", "chromium"],
        cwd=runtime,
        env={**env, "PLAYWRIGHT_SKIP_BROWSER_GC": "1"},
        check=True,
    )
    subprocess.run(["node", "-e", SMOKE], cwd=runtime, env=env, check=True, timeout=60)


def project_packages(directory):
    return {name: (directory / name).read_bytes() for name in PACKAGE_FILES}


def runtime_version(packages):
    return hashlib.sha256(
        b"".join(hashlib.sha256(packages[name]).digest() for name in PACKAGE_FILES)
    ).hexdigest()


def provision_runtime(project, destination):
    packages = project_packages(project)
    runtime = destination / runtime_version(packages)
    version = runtime.name
    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
    if runtime.exists():
        if not (runtime / "node_modules/playwright/cli.js").is_file():
            raise ValueError(
                "Project browser dependencies are unavailable in the installed runtime."
            )
        install_and_check_chromium(runtime, runtime_environment(runtime))
        return runtime

    browser_path = os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or str(
        destination / "browsers"
    )
    if not Path(browser_path).is_absolute():
        raise ValueError(
            "The preinstalled PLAYWRIGHT_BROWSERS_PATH must be an absolute path"
        )
    with tempfile.TemporaryDirectory(
        prefix=".provision-", dir=destination
    ) as directory:
        staging = Path(directory) / version
        staging.mkdir(mode=0o700)
        for name, contents in packages.items():
            (staging / name).write_bytes(contents)
        (staging / "browsers-path").write_text(browser_path)
        env = runtime_environment(staging)
        subprocess.run(
            [
                "npm",
                "ci",
                "--ignore-scripts",
                "--include=optional",
                "--no-audit",
                "--no-fund",
            ],
            cwd=staging,
            env=env,
            check=True,
            timeout=300,
        )
        install_and_check_chromium(staging, env)
        staging.rename(runtime)
    return runtime


def check_runtime(runtime):
    location = runtime / "browsers-path"
    if (
        not location.is_file()
        or not (runtime / "node_modules/playwright/cli.js").is_file()
        or not any(Path(location.read_text().strip()).glob("chromium_headless_shell-*"))
    ):
        raise ValueError(
            "Project browser environment is unavailable. Provision it through the Harness installer."
        )


def runtime_by_version(anchor, version):
    if version == anchor.name:
        return anchor
    candidate = anchor.parent / version
    if re.fullmatch(r"[0-9a-f]{64}", version) and not candidate.is_symlink():
        return candidate
    raise ValueError("Workspace has an unknown project browser runtime.")


def workspace_runtime(workspace, anchor):
    target = workspace / "node_modules"
    marker = target / ".agent-platform-browser-runtime"
    if not target.is_symlink() and not marker.is_symlink() and marker.is_file():
        runtime = runtime_by_version(anchor, marker.read_text())
    else:
        runtime = anchor
    check_runtime(runtime)
    return runtime


def prepared_runtime(anchor, packages):
    if project_packages(anchor) == packages:
        return anchor
    exact = runtime_by_version(anchor, runtime_version(packages))
    if (
        exact.is_dir()
        and not exact.is_symlink()
        and project_packages(exact) == packages
    ):
        return exact

    # Provisioning disables npm lifecycle scripts. A scripts-only edit can use
    # any previously prepared runtime with the same lock and other package inputs.
    for runtime in sorted(anchor.parent.iterdir()):
        if (
            runtime.is_symlink()
            or not runtime.is_dir()
            or not re.fullmatch(r"[0-9a-f]{64}", runtime.name)
            or not all((runtime / name).is_file() for name in PACKAGE_FILES)
        ):
            continue
        installed = project_packages(runtime)
        if installed["package-lock.json"] != packages["package-lock.json"]:
            continue
        if runtime_version(installed) != runtime.name:
            continue
        prior = json.loads(installed["package.json"])
        current = json.loads(packages["package.json"])
        prior.pop("scripts", None)
        current.pop("scripts", None)
        if prior == current:
            return runtime
    raise ValueError(
        "Project browser dependencies changed. Provision the environment for the new package lock."
    )


def record_workspace_installation(record, runtime):
    if record is None:
        return
    # npm ci replaces node_modules, including the per-copy version marker.
    # Keep the ownership record in the task's Git directory across that rebuild.
    with tempfile.TemporaryDirectory(
        prefix=".browser-runtime-", dir=record.parent
    ) as directory:
        staging = Path(directory) / record.name
        staging.write_text(runtime.name)
        staging.replace(record)


def copy_node_modules(source, destination):
    """Clone node_modules with copy-on-write on macOS APFS, falling back to a regular copy."""
    if sys.platform == "darwin":
        result = subprocess.run(
            ["cp", "-cRp", str(source), str(destination)],
            capture_output=True,
        )
        if result.returncode == 0:
            return
        if destination.exists() or destination.is_symlink():
            shutil.rmtree(destination, ignore_errors=True)
    shutil.copytree(source, destination, symlinks=True)


def prepare_workspace(workspace, anchor):
    runtime = prepared_runtime(anchor, project_packages(workspace))
    check_runtime(runtime)
    target = workspace / "node_modules"
    marker = target / ".agent-platform-browser-runtime"
    git_dir = workspace / ".git"
    record = (
        git_dir / marker.name if git_dir.is_dir() and not git_dir.is_symlink() else None
    )
    exists = os.path.lexists(target)
    if exists:
        if target.is_symlink() or not target.is_dir() or marker.is_symlink():
            raise ValueError(
                "Workspace already has a different browser dependency installation."
            )
        if marker.is_file():
            installed = marker.read_text()
            if installed == runtime.name:
                record_workspace_installation(record, runtime)
                return runtime
        else:
            npm_lock = target / ".package-lock.json"
            if (
                os.path.lexists(marker)
                or record is None
                or record.is_symlink()
                or not record.is_file()
                or npm_lock.is_symlink()
                or not npm_lock.is_file()
            ):
                raise ValueError(
                    "Workspace already has a different browser dependency installation."
                )
            tracked = subprocess.check_output(
                ["git", "ls-files", "-z", "--", "node_modules"],
                cwd=workspace,
                timeout=15,
            )
            ignored = subprocess.run(
                ["git", "check-ignore", "--quiet", "--", "node_modules"],
                cwd=workspace,
                timeout=15,
            )
            if tracked or ignored.returncode != 0:
                raise ValueError(
                    "Workspace already has a different browser dependency installation."
                )
            installed = record.read_text()
        previous = runtime_by_version(anchor, installed)
        if not previous.is_dir() or previous.is_symlink():
            raise ValueError(
                "Workspace already has a different browser dependency installation."
            )

    with tempfile.TemporaryDirectory(
        prefix=".browser-deps-", dir=workspace
    ) as directory:
        backup = Path(directory) / "previous"
        staging = Path(directory) / "node_modules"
        copy_node_modules(runtime / "node_modules", staging)
        (staging / marker.name).write_text(runtime.name)
        if exists:
            target.rename(backup)
        try:
            staging.rename(target)
        except OSError:
            if exists:
                backup.rename(target)
            raise
    record_workspace_installation(record, runtime)
    return runtime
