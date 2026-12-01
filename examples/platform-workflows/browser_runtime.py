"""Provision a project's locked browser environment during Harness installation."""

import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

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
        raise ValueError("The preinstalled PLAYWRIGHT_BROWSERS_PATH must be an absolute path")
    return dict(project_environment(), PLAYWRIGHT_BROWSERS_PATH=browser_path)


def install_and_check_chromium(runtime, env):
    # Playwright reuses complete downloads and handles transfer failures itself.
    subprocess.run(["node", "node_modules/playwright/cli.js", "install", "chromium"],
                   cwd=runtime, env={**env, "PLAYWRIGHT_SKIP_BROWSER_GC": "1"}, check=True)
    subprocess.run(["node", "-e", SMOKE], cwd=runtime, env=env, check=True, timeout=60)


def provision_runtime(project, destination):
    packages = {name: (project / name).read_bytes() for name in PACKAGE_FILES}
    version = hashlib.sha256(b"".join(
        hashlib.sha256(contents).digest() for contents in packages.values()
    )).hexdigest()
    runtime = destination / version
    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
    if runtime.exists():
        if not (runtime / "node_modules/playwright/cli.js").is_file():
            raise ValueError("Project browser dependencies are unavailable in the installed runtime.")
        install_and_check_chromium(runtime, runtime_environment(runtime))
        return runtime

    browser_path = os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or str(destination / "browsers")
    if not Path(browser_path).is_absolute():
        raise ValueError("The preinstalled PLAYWRIGHT_BROWSERS_PATH must be an absolute path")
    with tempfile.TemporaryDirectory(prefix=".provision-", dir=destination) as directory:
        staging = Path(directory) / version
        staging.mkdir(mode=0o700)
        for name, contents in packages.items():
            (staging / name).write_bytes(contents)
        (staging / "browsers-path").write_text(browser_path)
        env = runtime_environment(staging)
        subprocess.run(["npm", "ci", "--ignore-scripts", "--omit=optional", "--no-audit", "--no-fund"],
                       cwd=staging, env=env, check=True, timeout=300)
        install_and_check_chromium(staging, env)
        staging.rename(runtime)
    return runtime


def check_runtime(runtime):
    location = runtime / "browsers-path"
    if (not location.is_file() or not (runtime / "node_modules/playwright/cli.js").is_file()
            or not any(Path(location.read_text().strip()).glob("chromium_headless_shell-*"))):
        raise ValueError("Project browser environment is unavailable. Provision it through the Harness installer.")


def prepare_workspace(workspace, runtime):
    check_runtime(runtime)
    for name in PACKAGE_FILES:
        if (workspace / name).read_bytes() != (runtime / name).read_bytes():
            raise ValueError("Project browser dependencies changed. Provision the environment for the new package lock.")
    target = workspace / "node_modules"
    if os.path.lexists(target):
        marker = target / ".agent-platform-browser-runtime"
        if (target.is_symlink() or not target.is_dir() or not marker.is_file()
                or marker.read_text() != runtime.name):
            raise ValueError("Workspace already has a different browser dependency installation.")
        return
    with tempfile.TemporaryDirectory(prefix=".browser-deps-", dir=workspace) as directory:
        staging = Path(directory) / "node_modules"
        shutil.copytree(runtime / "node_modules", staging, symlinks=True)
        (staging / ".agent-platform-browser-runtime").write_text(runtime.name)
        staging.rename(target)
