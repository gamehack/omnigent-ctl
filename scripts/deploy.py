#!/usr/bin/env python3
"""Install and switch a GitHub-verified Omnigent control release on one POSIX host."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

REPO = "https://github.com/gamehack/omnigent-ctl.git"
API = "https://api.github.com/repos/gamehack/omnigent-ctl"
ENTRY = "bin/omnigent-ctl"
SKILL = "SKILL.md"


class DeploymentError(Exception):
    pass


def run(command, *, purpose, cwd=None, env=None):
    result = subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True)
    if result.returncode:
        raise DeploymentError(purpose)
    return result.stdout.strip()


def verify_remote(sha):
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise DeploymentError("a full Git commit SHA is required")
    output = run(["git", "ls-remote", "--exit-code", REPO, "refs/heads/main"],
                 purpose="GitHub main could not be read")
    if output.split() != [sha, "refs/heads/main"]:
        raise DeploymentError("candidate is not the current GitHub main commit")
    url = f"{API}/actions/workflows/test.yml/runs?head_sha={sha}&event=push"
    with urlopen(Request(url, headers={"User-Agent": "omnigent-ctl-deploy"}), timeout=15) as response:
        runs = json.load(response)["workflow_runs"]
    if not any(run["head_sha"] == sha and run["head_branch"] == "main"
               and run["conclusion"] == "success" for run in runs):
        raise DeploymentError("GitHub main CI has no successful run for the candidate")


def replace_link(path, target):
    # Stage on the same filesystem as the link being changed.
    with tempfile.TemporaryDirectory(prefix=".omnigent-switch-", dir=path.parent) as tmp:
        link = Path(tmp) / "link"
        link.symlink_to(target)
        link.replace(path)


def ready(release):
    return (release / ENTRY).is_file() and (release / SKILL).is_file()


def bind_endpoints(root, endpoints, candidate):
    """Migrate legacy entry points to a shared pointer using byte-identical copies."""
    current = root / "current"
    states = [path.exists() or path.is_symlink() for path, _ in endpoints]
    if not current.is_symlink():
        if current.exists() or any(states) != all(states):
            raise DeploymentError("entry layout cannot be migrated safely")
        if all(states):
            legacy = Path(tempfile.mkdtemp(prefix="legacy-", dir=root))
            (legacy / "bin").mkdir()
            for path, relative in endpoints:
                if not path.is_file():
                    raise DeploymentError("legacy entry is not a regular file")
                shutil.copy2(path, legacy / relative)
            if not ready(legacy):
                raise DeploymentError("legacy backup did not verify")
            replace_link(current, legacy)
        else:
            # On a first install each link is valid as soon as it appears.
            replace_link(current, candidate)

    for path, relative in endpoints:
        target = current / relative
        if path.is_symlink() and path.readlink() == target:
            continue
        if (path.exists() or path.is_symlink()) and (
            not path.is_file() or path.read_bytes() != target.read_bytes()
        ):
            raise DeploymentError("existing entry differs from the preserved backup")
        path.parent.mkdir(parents=True, exist_ok=True)
        replace_link(path, target)


def promote(root, endpoints, release):
    if not ready(release):
        raise DeploymentError("release is not ready")
    bind_endpoints(root, endpoints, release)
    current = root / "current"
    if current.is_symlink() and current.resolve() != release:
        replace_link(root / "previous", current.resolve())
    replace_link(current, release)


def rollback(root):
    previous = root / "previous"
    current = root / "current"
    if not previous.is_symlink() or not ready(previous.resolve()):
        raise DeploymentError("no verified previous release is available")
    replace_link(current, previous.resolve())


def install(root, sha, uv):
    verify_remote(sha)
    # Check the operator reference before creating the candidate directory.
    server = os.environ.get("OMNIGENT_CTL_SERVER")
    if server:
        parts = urlsplit(server)
        if (parts.scheme != "https" or not parts.hostname or parts.username is not None
                or (parts.port is not None and parts.port <= 0)
                or not re.fullmatch(r"https://[A-Za-z0-9.\-:\[\]/_~]+", server)):
            raise DeploymentError("operator server must be an explicit HTTPS URL")

    release = root / "releases" / sha
    release.parent.mkdir(exist_ok=True)
    try:
        release.mkdir()
    except FileExistsError:
        raise DeploymentError("release directory already exists") from None
    try:
        source = release / "source"
        run(["git", "init", str(source)], purpose="release repository setup failed")
        run(["git", "fetch", "--depth=1", REPO, sha],
            cwd=source, purpose="fixed GitHub commit could not be fetched")
        run(["git", "checkout", "--detach", "FETCH_HEAD"],
            cwd=source, purpose="fixed release checkout failed")
        if run(["git", "rev-parse", "HEAD"], cwd=source, purpose="commit check failed") != sha:
            raise DeploymentError("checked-out commit does not match")
        env = {**os.environ, "UV_PROJECT_ENVIRONMENT": str(release / "venv")}
        run([uv, "--no-config", "sync", "--locked", "--no-dev", "--no-editable",
             "--python", "3.12"], cwd=source, env=env, purpose="locked environment install failed")

        skill = (source / "examples/omnigent-control/SKILL.md").read_text()
        if server:
            skill = skill.replace("https://example.invalid", server)
        (release / SKILL).write_text(skill)
        (release / "bin").mkdir()
        cli = release / "venv" / ENTRY
        (release / ENTRY).symlink_to(cli)
        version = run([str(cli), "--version"], purpose="candidate version check failed")
        for command in ("hosts", "agents", "sessions", "session", "plan", "dispatch", "result", "cancel", "journal"):
            run([str(cli), command, "--help"], purpose="candidate help check failed")
        run([str(cli), "journal", "init"], purpose="persistent journal verification failed")
        (release / "release.txt").write_text(f"{sha}\n{version}\n")
        return release
    except BaseException:
        shutil.rmtree(release)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    home = Path.home()
    parser.add_argument("--root", type=Path, default=home / ".local/share/omnigent-ctl-deploy")
    parser.add_argument("--launcher", type=Path, default=home / ".local/bin/omnigent-ctl")
    parser.add_argument("--skill", type=Path,
                        default=home / ".agents/skills/omnigent-control/SKILL.md")
    parser.add_argument("--uv", default="uv")
    commands = parser.add_subparsers(dest="command", required=True)
    deploy = commands.add_parser("deploy")
    deploy.add_argument("sha")
    commands.add_parser("rollback")
    commands.add_parser("status")
    args = parser.parse_args()

    os.umask(0o077)
    root = args.root.absolute()
    try:
        root.mkdir(parents=True, exist_ok=True)
        with (root / "deploy.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if args.command == "deploy":
                release = install(root, args.sha, args.uv)
                promote(root, ((args.launcher, ENTRY), (args.skill, SKILL)), release)
            elif args.command == "rollback":
                rollback(root)
            for name in ("current", "previous"):
                link = root / name
                print(f"{name}:", link.resolve().name if link.is_symlink() else "absent")
    except DeploymentError as exc:
        parser.exit(1, f"{exc}\n")
    except BlockingIOError:
        parser.exit(1, "another deployment is active\n")
    except (OSError, ValueError, KeyError):
        parser.exit(1, "deployment environment or GitHub check failed\n")


if __name__ == "__main__":
    main()
